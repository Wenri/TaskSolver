"""Unified Agent Client Protocol (ACP v1) + TaskSolver strict-superset interface & stdio server.

Exposes:
  * Every ACP v1 schema, session, capability, content-block, MCP, permission, elicitation,
    filesystem, terminal, and server type from :mod:`wirecap.runtime.acp`.
  * :class:`TaskSolverACPSession` — extends :class:`ACPSession` with ``Question`` inputs and
    TaskSolver's ``TaskSpec`` + ``ParsedAnswer`` parse-retry loops (:meth:`run_once`,
    :meth:`rough_guess`) over stateful multi-turn ACP sessions.
  * :class:`DirectModelACPDriver` — adapts any non-CLI TaskSolver ``ModelBackend`` (HTTP and
    local VLM models) into a full stateful ACP v1 :class:`ACPBackendDriver` with session
    persistence, fork, load replay, and streaming updates.
  * :func:`create_acp_driver` & ``python -m tasksolver.acp`` — launch any TaskSolver backend
    as a wire-compliant NDJSON ACP v1 stdio agent server.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import sys
import threading
import uuid
from typing import TYPE_CHECKING, Final, cast

from loguru import logger

from wirecap.decode.turns import Usage
from wirecap.runtime.acp import (
    AGENT_METHODS,
    CLIENT_METHODS,
    PROTOCOL_METHODS,
    PROTOCOL_VERSION,
    ACPBackendDriver,
    ACPClientHandlers,
    ACPError,
    ACPMcpServer,
    ACPServer,
    ACPSession,
    ACPTurnResult,
    ACPUsage,
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    Annotations,
    AudioContent,
    AuthEnvVar,
    AuthMethod,
    AvailableCommand,
    AvailableCommandsUpdate,
    BlobResourceContents,
    ClientCapabilities,
    ConfigOptionUpdate,
    ContentBlock,
    Cost,
    CurrentModeUpdate,
    CustomSessionUpdate,
    ElicitationCallback,
    ElicitationCapabilities,
    ElicitationRequest,
    ElicitationResponse,
    EmbeddedResource,
    EmbeddedResourcePayload,
    EnvVariable,
    ErrorCode,
    FileSystemCapabilities,
    FileSystemHandler,
    HttpHeader,
    ImageContent,
    Implementation,
    InitializeRequest,
    InitializeResponse,
    JSONRPCPeer,
    ListSessionsResponse,
    LocalFileSystemHandler,
    LocalTerminalManager,
    McpCapabilities,
    McpServerAcp,
    McpServerHttp,
    McpServerSse,
    McpServerStdio,
    PermissionCallback,
    PermissionCancelled,
    PermissionDecision,
    PermissionOption,
    PermissionOptionKind,
    PermissionOutcome,
    PermissionPolicy,
    PermissionSelected,
    PlanEntry,
    PlanPriority,
    PlanRemovedUpdate,
    PlanSnapshot,
    PlanStatus,
    PlanStructuredUpdate,
    PositionEncoding,
    PromptCapabilities,
    PromptInput,
    PromptResponse,
    RequestPermissionRequest,
    RequestPermissionResponse,
    ResourceLink,
    Role,
    SessionCapabilities,
    SessionConfigBoolean,
    SessionConfigOption,
    SessionConfigSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
    SessionInfo,
    SessionInfoUpdate,
    SessionMode,
    SessionModeState,
    SessionNotification,
    SessionSetupState,
    SessionStreamEvent,
    SessionUpdate,
    StopReason,
    StreamStopEvent,
    StreamUpdateEvent,
    SubprocessACPDriver,
    SubprocessJSONRPC,
    TerminalExitStatus,
    TerminalHandler,
    TerminalOutputResponse,
    TextContent,
    TextResourceContents,
    ToolCall,
    ToolCallBlockContent,
    ToolCallContent,
    ToolCallDiff,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallStatus,
    ToolCallTerminal,
    ToolCallUpdate,
    ToolKind,
    TurnAccumulator,
    TurnStream,
    UpdateCallback,
    UsageUpdate,
    UserMessageChunk,
    acp_to_mcp_servers,
    config_option_from_wire,
    content_block_from_wire,
    format_block_as_text,
    load_capture_turns,
    make_default_permission_handlers,
    mcp_server_from_wire,
    mcp_servers_to_acp,
    normalize_prompt_blocks,
    resolve_permission,
    session_update_from_wire,
    utf8_tail_truncate,
)
from wirecap.runtime.mcp import MCPServers
from wirecap.types import JSONObject

from .cli_backend import CLIPayload, CLIResult, Message
from .common import (
    ParsedAnswer,
    Question,
    ResponseMetadata,
    TaskSpec,
    attach_response_metadata,
    extract_explicit_reasoning_output,
)
from .exceptions import GPTMaxTriesExceededException, GPTOutputParseException
from .keychain import KeyChain

if TYPE_CHECKING:
    from .agent import ModelBackend

type RichPromptInput = PromptInput | Question


class RawTextAnswer(ParsedAnswer):
    """Identity :class:`ParsedAnswer` used when running unparsed ACP chat turns on direct models."""

    def __init__(self, text: str) -> None:
        super().__init__()
        self.text = text

    @staticmethod
    def parser(gpt_raw: str) -> RawTextAnswer:
        return RawTextAnswer(gpt_raw)

    def __str__(self) -> str:
        return self.text


def default_raw_task() -> TaskSpec:
    return TaskSpec(
        name="acp_raw_prompt",
        description="Respond helpfully to the user prompt.",
        answer_type=RawTextAnswer,
        followup_func=None,
        completed_func=None,
    )


def coerce_prompt_blocks(prompt: RichPromptInput, *, save_images_dir: str | Path | None = None) -> list[ContentBlock]:
    if isinstance(prompt, Question):
        return prompt.to_acp_blocks(save_images_dir=save_images_dir)
    return normalize_prompt_blocks(prompt)


class TaskSolverACPSession(ACPSession):
    """ACP v1 session enriched with ``Question`` inputs and ``TaskSpec`` parse-retry methods."""

    def __init__(
        self,
        driver: ACPBackendDriver,
        setup: SessionSetupState,
        *,
        cwd: str,
        additional_directories: Sequence[str] = (),
        replayed_updates: Sequence[SessionUpdate] = (),
        task: TaskSpec | None = None,
        backend_label: str = "LLM",
    ) -> None:
        super().__init__(
            driver,
            setup,
            cwd=cwd,
            additional_directories=additional_directories,
            replayed_updates=replayed_updates,
        )
        self.task: TaskSpec | None = task
        self.backend_label: str = backend_label
        self._task_primed: bool = bool(replayed_updates)

    @classmethod
    def wrap(
        cls,
        session: ACPSession,
        *,
        task: TaskSpec | None = None,
        backend_label: str = "LLM",
    ) -> TaskSolverACPSession:
        if isinstance(session, cls):
            if task is not None:
                session.task = task
            return session
        setup = SessionSetupState(
            session_id=session.session_id,
            modes=session.modes,
            config_options=session.config_options,
            meta=session.meta,
        )
        wrapped = cls(
            session.driver,
            setup,
            cwd=session.cwd,
            additional_directories=session.additional_directories,
            replayed_updates=session.replayed_updates,
            task=task,
            backend_label=backend_label,
        )
        wrapped.available_commands = session.available_commands
        wrapped.plan = session.plan
        wrapped.title = session.title
        wrapped.updated_at = session.updated_at
        wrapped._owns_driver = session._owns_driver
        with session.driver._sessions_lock:
            session.driver._sessions[wrapped.session_id] = wrapped
        return wrapped

    def prompt_stream(
        self,
        prompt: RichPromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        if self._closed:
            raise RuntimeError(f"ACPSession {self._session_id!r} is closed")
        blocks = coerce_prompt_blocks(prompt)
        return self._driver.start_prompt_stream(
            self,
            blocks,
            timeout=self._driver.timeout if timeout is None else timeout,
            meta=meta,
        )

    def prompt(
        self,
        prompt: RichPromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> ACPTurnResult:
        stream = self.prompt_stream(prompt, timeout=timeout, meta=meta)
        effective_timeout = self._driver.timeout if timeout is None else timeout
        res = stream.result(timeout=effective_timeout)
        self._turns_history.append(res)
        return res

    def ask(
        self,
        prompt: RichPromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> ACPTurnResult:
        return self.prompt(prompt, timeout=timeout, meta=meta)

    async def prompt_async(
        self,
        prompt: RichPromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> ACPTurnResult:
        if isinstance(prompt, Question):
            return await super().prompt_async(prompt.to_acp_blocks(), timeout=timeout, meta=meta)
        return await super().prompt_async(prompt, timeout=timeout, meta=meta)

    def steer(self, prompt: RichPromptInput) -> None:
        if isinstance(prompt, Question):
            super().steer(prompt.to_acp_blocks())
        else:
            super().steer(prompt)

    def fork(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        additional_directories: Sequence[str | os.PathLike[str]] | None = None,
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> TaskSolverACPSession:
        forked = super().fork(
            cwd=cwd,
            additional_directories=additional_directories,
            mcp_servers=mcp_servers,
            meta=meta,
        )
        wrapped = TaskSolverACPSession.wrap(forked, task=self.task, backend_label=self.backend_label)
        wrapped._task_primed = self._task_primed
        return wrapped

    def rough_guess(
        self,
        question: Question,
        max_tokens: int = 1000,
        *,
        max_tries: int = 1,
        timeout: float | None = None,
        on_update: Callable[[SessionNotification], None] | None = None,
    ) -> CLIResult:
        """Execute a structured ``Question`` turn over this stateful ACP session with parse retries.

        Returns TaskSolver's canonical 4-tuple ``(parsed_answer, raw_message, [metadata], payload)``.
        """
        if self.task is None:
            raise ValueError("TaskSolverACPSession requires a TaskSpec to parse responses")
        blocks = question.to_acp_blocks()
        payload: CLIPayload = {
            "prompt": [b.to_wire() for b in blocks],
            "max_tokens": max_tokens,
            "workspace": self.cwd,
        }
        reattempt = 0
        current_prompt: list[ContentBlock] = blocks
        while True:
            stream = self.prompt_stream(current_prompt, timeout=timeout)
            if on_update is not None:
                for ev in stream:
                    if isinstance(ev, StreamUpdateEvent):
                        on_update(ev.notification)
            turn_res = stream.result(timeout=self._driver.timeout if timeout is None else timeout)
            self._turns_history.append(turn_res)
            msg: Message = {"role": "assistant", "content": turn_res.text}
            meta_list: list[ResponseMetadata] = [turn_res.metadata()]
            try:
                parsed = attach_response_metadata(
                    self.task.answer_type.parser(turn_res.text),
                    response_metadata=meta_list[0],
                    request_payload=payload,
                )
            except GPTOutputParseException as exc:
                reattempt += 1
                if reattempt > max_tries:
                    logger.error(f"max tries ({max_tries}) exceeded on ACP session {self.session_id}.")
                    raise GPTMaxTriesExceededException(
                        f"Failed to parse {self.backend_label} ACP response after {reattempt} attempts: {exc}",
                        raw_response=msg,
                        response_metadata=meta_list,
                        request_payload=payload,
                    ) from exc
                logger.warning(f"Reattempt #{reattempt} on ACP session {self.session_id} ({self.backend_label})")
                current_prompt = [
                    TextContent(
                        text=(
                            f"Your previous reply failed output parsing ({exc}). "
                            "Please re-state your answer strictly in the required format."
                        )
                    )
                ]
                continue
            return parsed, msg, meta_list, payload

    def run_once(
        self,
        question: Question,
        max_tokens: int = 1000,
        *,
        max_tries: int = 1,
        timeout: float | None = None,
        include_task_header: bool | None = None,
        on_update: Callable[[SessionNotification], None] | None = None,
    ) -> CLIResult:
        """Run ``question`` through ``task.first_question`` on the first turn of this session (or
        when ``include_task_header=True``) and parse into the canonical 4-tuple."""
        if self.task is None:
            raise ValueError("TaskSolverACPSession requires a TaskSpec to build a question")
        use_header = (not self._task_primed) if include_task_header is None else include_task_header
        assembled = self.task.first_question(question) if use_header else question
        result = self.rough_guess(
            assembled,
            max_tokens=max_tokens,
            max_tries=max_tries,
            timeout=timeout,
            on_update=on_update,
        )
        self._task_primed = True
        return result


@dataclass
class _DirectTurnEntry:
    role: Role
    blocks: tuple[ContentBlock, ...]
    thought: str = ""


@dataclass
class _DirectSessionRecord:
    session_id: str
    cwd: str
    additional_directories: tuple[str, ...]
    mode: str = "chat"
    model: str | None = None
    title: str | None = None
    updated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    history: list[_DirectTurnEntry] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)


_DIRECT_MODES: Final[tuple[SessionMode, ...]] = (
    SessionMode("chat", "Chat", "Direct multimodal VLM/LLM completion without local tool execution."),
)


class DirectModelACPDriver(ACPBackendDriver):
    """Stateful ACP v1 adapter wrapping any non-CLI TaskSolver ``ModelBackend``."""

    backend_name = "direct"

    def __init__(
        self,
        backend: ModelBackend,
        *,
        model_name: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        timeout: float = 300.0,
        max_tokens: int = 2048,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy = "allow_once",
    ) -> None:
        ws = str(Path(workspace).resolve()) if workspace is not None else os.getcwd()
        eff_handlers = handlers or ACPClientHandlers.local_defaults(
            workspace=ws,
            permission_policy=permission_policy,
        )
        super().__init__(handlers=eff_handlers, timeout=timeout)
        self.backend = backend
        self.workspace = ws
        self.max_tokens = max_tokens
        detected = getattr(backend, "model", None)
        self._default_model: str | None = model_name or (detected if isinstance(detected, str) else None)
        self._records: dict[str, _DirectSessionRecord] = {}
        self._store_lock = threading.Lock()

    def _config_options(self, rec: _DirectSessionRecord) -> tuple[SessionConfigOption, ...]:
        mval = rec.model or "default"
        mopts = [SessionConfigSelectOption("default", "Default")]
        if rec.model and rec.model != "default":
            mopts.append(SessionConfigSelectOption(rec.model, rec.model))
        return (
            SessionConfigSelect(
                id="mode",
                name="Mode",
                category="mode",
                current_value=rec.mode,
                options=(SessionConfigSelectOption("chat", "Chat"),),
            ),
            SessionConfigSelect(
                id="model",
                name="Model",
                category="model",
                current_value=mval,
                options=tuple(mopts),
            ),
        )

    def _setup(self, rec: _DirectSessionRecord) -> SessionSetupState:
        return SessionSetupState(
            session_id=rec.session_id,
            modes=SessionModeState(current_mode_id=rec.mode, available_modes=_DIRECT_MODES),
            config_options=self._config_options(rec),
        )

    def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse:
        _ = request
        if self._init_response is not None:
            return self._init_response
        caps = AgentCapabilities(
            load_session=True,
            prompt_capabilities=PromptCapabilities(image=True, audio=False, embedded_context=True),
            mcp_capabilities=McpCapabilities(http=False, sse=False),
            session_capabilities=SessionCapabilities(
                list=True,
                resume=True,
                close=True,
                delete=True,
                fork=True,
                additional_directories=True,
            ),
            logout=False,
        )
        resp = InitializeResponse(
            protocol_version=1,
            agent_capabilities=caps,
            auth_methods=(),
            agent_info=Implementation(
                name="tasksolver-direct-acp",
                version="0.1.0",
                title=f"TaskSolver Direct ACP ({type(self.backend).__name__})",
            ),
        )
        self._init_response = resp
        return resp

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = (mcp_servers, meta)
        sid = str(uuid.uuid4())
        rec = _DirectSessionRecord(
            session_id=sid,
            cwd=cwd,
            additional_directories=tuple(additional_directories),
            model=self._default_model,
        )
        with self._store_lock:
            self._records[sid] = rec
        return self._setup(rec)

    def _resume_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = (mcp_servers, meta)
        with self._store_lock:
            rec = self._records.get(session_id)
            if rec is None:
                raise ACPError.resource_not_found(f"session://{session_id}")
            rec.cwd = cwd
            if additional_directories:
                rec.additional_directories = tuple(additional_directories)
        return self._setup(rec)

    def _load_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> tuple[SessionSetupState, list[SessionUpdate]]:
        setup = self._resume_session_raw(
            session_id, cwd, additional_directories=additional_directories, mcp_servers=mcp_servers, meta=meta
        )
        with self._store_lock:
            rec = self._records[session_id]
            entries = list(rec.history)
        replayed: list[SessionUpdate] = []
        for entry in entries:
            if entry.thought:
                t_upd: SessionUpdate = AgentThoughtChunk(content=TextContent(text=entry.thought))
                replayed.append(t_upd)
                self._route_session_notification(SessionNotification(session_id=session_id, update=t_upd))
            for blk in entry.blocks:
                upd: SessionUpdate = (
                    UserMessageChunk(content=blk) if entry.role == "user" else AgentMessageChunk(content=blk)
                )
                replayed.append(upd)
                self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
        return setup, replayed

    def list_sessions(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        cursor: str | None = None,
        meta: JSONObject | None = None,
    ) -> ListSessionsResponse:
        _ = (cursor, meta)
        filter_cwd = self._abs_path(cwd) if cwd is not None else None
        with self._store_lock:
            recs = [
                r for r in self._records.values()
                if filter_cwd is None or r.cwd == filter_cwd
            ]
        recs.sort(key=lambda r: r.updated_at, reverse=True)
        return ListSessionsResponse(
            sessions=tuple(
                SessionInfo(
                    session_id=r.session_id,
                    cwd=r.cwd,
                    additional_directories=r.additional_directories,
                    title=r.title,
                    updated_at=r.updated_at,
                )
                for r in recs
            )
        )

    def _fork_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = (mcp_servers, meta)
        with self._store_lock:
            src = self._records.get(session_id)
            if src is None:
                raise ACPError.resource_not_found(f"session://{session_id}")
            new_id = str(uuid.uuid4())
            cloned = _DirectSessionRecord(
                session_id=new_id,
                cwd=cwd,
                additional_directories=tuple(additional_directories) if additional_directories else src.additional_directories,
                mode=src.mode,
                model=src.model,
                title=f"{src.title or 'Session'} (fork)",
                history=list(src.history),
            )
            self._records[new_id] = cloned
        return self._setup(cloned)

    def close_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self.cancel_session(session_id)
        self._unregister_session(session_id)

    def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self.close_session(session_id)
        with self._store_lock:
            _ = self._records.pop(session_id, None)

    def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        with self._store_lock:
            rec = self._records.get(session_id)
            if rec is None:
                raise ACPError.resource_not_found(f"session://{session_id}")
            rec.mode = mode_id
        self._route_session_notification(
            SessionNotification(session_id=session_id, update=CurrentModeUpdate(current_mode_id=mode_id))
        )

    def set_session_model(self, session_id: str, model_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        with self._store_lock:
            rec = self._records.get(session_id)
            if rec is None:
                raise ACPError.resource_not_found(f"session://{session_id}")
            rec.model = None if model_id == "default" else model_id
            if rec.model is not None and hasattr(self.backend, "model"):
                try:
                    setattr(self.backend, "model", rec.model)
                except AttributeError:
                    pass
        self._route_session_notification(
            SessionNotification(
                session_id=session_id,
                update=ConfigOptionUpdate(config_options=self._config_options(rec)),
            )
        )

    def set_session_config_option(
        self,
        session_id: str,
        config_id: str,
        value: str | bool,
        *,
        meta: JSONObject | None = None,
    ) -> tuple[SessionConfigOption, ...]:
        _ = meta
        val_str = str(value).lower() if isinstance(value, bool) else value
        if config_id == "mode":
            self.set_session_mode(session_id, val_str)
        elif config_id == "model":
            self.set_session_model(session_id, val_str)
        else:
            raise ACPError.invalid_params(f"Unsupported direct model config option {config_id!r}")
        with self._store_lock:
            rec = self._records[session_id]
        return self._config_options(rec)

    def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        with self._store_lock:
            rec = self._records.get(session_id)
        if rec is not None:
            rec.cancel_event.set()

    @staticmethod
    def _extract_raw_text_and_meta(backend: ModelBackend, q: Question, max_tokens: int) -> tuple[str, object]:
        #Temporarily swap raw task if backend uses a strict TaskSpec parser so raw ACP prompts never fail parsing.
        orig_task = getattr(backend, "task", None)
        raw_task = default_raw_task()
        swapped = False
        if orig_task is not raw_task:
            try:
                setattr(backend, "task", raw_task)
                swapped = True
            except AttributeError:
                swapped = False
        try:
            parsed, raw_resp, meta, _ = backend.rough_guess(q, max_tokens=max_tokens)
        finally:
            if swapped:
                setattr(backend, "task", orig_task)
        if isinstance(raw_resp, Mapping):
            c = cast(Mapping[str, object], raw_resp).get("content")
            if isinstance(c, str):
                return c, meta
        return str(parsed), meta

    @staticmethod
    def _usage_from_meta(meta: object) -> Usage | None:
        target: Mapping[str, object] | None = None
        if isinstance(meta, list) and meta and isinstance(meta[0], Mapping):
            target = cast(Mapping[str, object], meta[0])
        elif isinstance(meta, Mapping):
            target = cast(Mapping[str, object], meta)
        if target is None:
            return None
        u = target.get("usage")
        if isinstance(u, Usage):
            return u
        if isinstance(u, Mapping):
            um = cast(Mapping[str, object], u)

            def _gi(*keys: str) -> int:
                for k in keys:
                    v = um.get(k)
                    if isinstance(v, int) and not isinstance(v, bool):
                        return v
                return 0

            inp = _gi("prompt_tokens", "input_tokens")
            out = _gi("completion_tokens", "output_tokens")
            tot = _gi("total_tokens") or (inp + out)
            return Usage(input_tokens=inp, output_tokens=out, total_tokens=tot, raw=dict(um))
        return None

    def start_prompt_stream(
        self,
        session: ACPSession,
        blocks: Sequence[ContentBlock],
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        _ = (timeout, meta)
        with self._store_lock:
            rec = self._records.get(session.session_id)
            if rec is None:
                rec = _DirectSessionRecord(
                    session_id=session.session_id,
                    cwd=session.cwd,
                    additional_directories=session.additional_directories,
                    model=self._default_model,
                )
                self._records[session.session_id] = rec
            rec.cancel_event = threading.Event()
            prior = list(rec.history)

        acc = TurnAccumulator(session.session_id)
        stream = TurnStream(lambda: self.cancel_session(session.session_id))
        with session._lock:
            if session._active_stream is not None:
                raise RuntimeError(f"Session {session.session_id!r} already has an active prompt turn")
            session._active_stream = stream

        def _emit(upd: SessionUpdate) -> None:
            acc.feed(upd)
            self._route_session_notification(SessionNotification(session_id=session.session_id, update=upd))

        def _worker() -> None:
            try:
                if rec.cancel_event.is_set():
                    resp = PromptResponse(stop_reason="cancelled")
                    stream.finish(resp, acc.build(resp, model=rec.model, mode=rec.mode, workspace=rec.cwd))
                    return

                full_q = Question([])
                if prior:
                    transcript_lines: list[object] = []
                    for entry in prior:
                        prefix = "User:" if entry.role == "user" else "Assistant:"
                        transcript_lines.append(prefix)
                        transcript_lines.extend(Question.from_acp_blocks(entry.blocks).question_components)
                    transcript_lines.append("User:")
                    full_q.append_question(Question(transcript_lines))
                full_q.append_question(Question.from_acp_blocks(blocks))

                text, raw_meta = self._extract_raw_text_and_meta(self.backend, full_q, self.max_tokens)
                if rec.cancel_event.is_set():
                    resp = PromptResponse(stop_reason="cancelled")
                    stream.finish(resp, acc.build(resp, model=rec.model, mode=rec.mode, workspace=rec.cwd))
                    return

                reasoning = extract_explicit_reasoning_output(raw_meta) or ""
                if reasoning:
                    _emit(AgentThoughtChunk(content=TextContent(text=reasoning)))
                if text:
                    _emit(AgentMessageChunk(content=TextContent(text=text)))

                wire_u = self._usage_from_meta(raw_meta)
                acp_u: ACPUsage | None = None
                if wire_u is not None:
                    acp_u = ACPUsage.from_wirecap_usage(wire_u)
                    _emit(UsageUpdate(used=wire_u.total_tokens, size=max(wire_u.total_tokens, 128_000)))

                now_iso = datetime.now(timezone.utc).isoformat()
                with self._store_lock:
                    rec.history.append(_DirectTurnEntry(role="user", blocks=tuple(blocks)))
                    rec.history.append(
                        _DirectTurnEntry(role="assistant", blocks=(TextContent(text=text),), thought=reasoning)
                    )
                    rec.updated_at = now_iso
                    if rec.title is None:
                        first_txt = " ".join(b.text for b in blocks if isinstance(b, TextContent)).strip()
                        if first_txt:
                            rec.title = first_txt[:80]
                _emit(SessionInfoUpdate(title=rec.title, updated_at=now_iso))

                resp = PromptResponse(stop_reason="end_turn", usage=acp_u)
                res = acc.build(
                    resp,
                    model=rec.model,
                    mode=rec.mode,
                    workspace=rec.cwd,
                    wire_usage=wire_u,
                    raw_result=raw_meta,
                    fallback_text=text,
                )
                stream.finish(resp, res)
            except BaseException as exc:
                stream.fail(exc)
            finally:
                with session._lock:
                    if session._active_stream is stream:
                        session._active_stream = None

        threading.Thread(target=_worker, name=f"direct-acp-{session.session_id[:8]}", daemon=True).start()
        return stream


def create_acp_driver(
    vision_model: str = "claude-code",
    *,
    api_key: str | KeyChain | None = None,
    workspace: str | None = None,
    mcp_servers: MCPServers | None = None,
    chat: bool = False,
    handlers: ACPClientHandlers | None = None,
    permission_policy: PermissionPolicy = "allow_once",
    mode: str | None = None,
    backend_options: dict[str, object] | None = None,
) -> ACPBackendDriver:
    """Instantiate an :class:`ACPBackendDriver` for any TaskSolver ``vision_model`` identifier."""
    from .agent import Agent

    agent = Agent(
        api_key,
        default_raw_task(),
        vision_model=vision_model,
        mcp_servers=mcp_servers,
        workspace=workspace,
        chat=chat,
        backend_options=backend_options,
    )
    return agent.acp_client(handlers=handlers, permission_policy=permission_policy, mode=mode)


def serve_acp_stdio(
    vision_model: str = "claude-code",
    *,
    api_key: str | None = None,
    workspace: str | None = None,
    chat: bool = False,
    permission_policy: PermissionPolicy = "allow_once",
    mode: str | None = None,
) -> None:
    """Run a wire-compliant NDJSON ACP v1 stdio server backed by ``vision_model``."""
    driver = create_acp_driver(
        vision_model,
        api_key=api_key,
        workspace=workspace,
        chat=chat,
        permission_policy=permission_policy,
        mode=mode,
    )
    server = ACPServer(driver)
    server.serve_forever()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tasksolver.acp",
        description="Serve any TaskSolver backend as a wire-compliant ACP v1 stdio agent.",
    )
    _ = parser.add_argument(
        "--model",
        "-m",
        default="claude-code",
        help="TaskSolver vision_model alias (e.g. claude-code, codex, agy, kimi-code, gpt-4o).",
    )
    _ = parser.add_argument("--workspace", "-w", default=None, help="Default workspace directory.")
    _ = parser.add_argument("--api-key", default=None, help="Optional explicit API key.")
    _ = parser.add_argument("--chat", action="store_true", help="Enable plain chat mode on CLI backends.")
    _ = parser.add_argument(
        "--permission-policy",
        choices=("allow_once", "allow_always", "reject_once"),
        default="allow_once",
        help="Fallback permission policy when the ACP client delegates approvals.",
    )
    _ = parser.add_argument("--mode", default=None, help="Initial session mode override.")
    parsed_ns = cast(Mapping[str, object], vars(parser.parse_args(list(argv) if argv is not None else sys.argv[1:])))

    raw_policy = parsed_ns.get("permission_policy")
    policy: PermissionPolicy = (
        raw_policy if raw_policy in ("allow_once", "allow_always", "reject_once") else "allow_once"
    )
    raw_key = parsed_ns.get("api_key")
    raw_ws = parsed_ns.get("workspace")
    raw_mode = parsed_ns.get("mode")
    serve_acp_stdio(
        vision_model=str(parsed_ns.get("model") or "claude-code"),
        api_key=raw_key if isinstance(raw_key, str) else None,
        workspace=raw_ws if isinstance(raw_ws, str) else None,
        chat=bool(parsed_ns.get("chat")),
        permission_policy=policy,
        mode=raw_mode if isinstance(raw_mode, str) else None,
    )
    return 0


__all__ = [
    "AGENT_METHODS",
    "CLIENT_METHODS",
    "PROTOCOL_METHODS",
    "PROTOCOL_VERSION",
    "ACPBackendDriver",
    "ACPClientHandlers",
    "ACPError",
    "ACPMcpServer",
    "ACPServer",
    "ACPSession",
    "ACPTurnResult",
    "ACPUsage",
    "AgentCapabilities",
    "AgentMessageChunk",
    "AgentThoughtChunk",
    "Annotations",
    "AudioContent",
    "AuthEnvVar",
    "AuthMethod",
    "AvailableCommand",
    "AvailableCommandsUpdate",
    "BlobResourceContents",
    "ClientCapabilities",
    "ConfigOptionUpdate",
    "ContentBlock",
    "Cost",
    "CurrentModeUpdate",
    "CustomSessionUpdate",
    "DirectModelACPDriver",
    "ElicitationCallback",
    "ElicitationCapabilities",
    "ElicitationRequest",
    "ElicitationResponse",
    "EmbeddedResource",
    "EmbeddedResourcePayload",
    "EnvVariable",
    "ErrorCode",
    "FileSystemCapabilities",
    "FileSystemHandler",
    "HttpHeader",
    "ImageContent",
    "Implementation",
    "InitializeRequest",
    "InitializeResponse",
    "JSONRPCPeer",
    "ListSessionsResponse",
    "LocalFileSystemHandler",
    "LocalTerminalManager",
    "McpCapabilities",
    "McpServerAcp",
    "McpServerHttp",
    "McpServerSse",
    "McpServerStdio",
    "PermissionCallback",
    "PermissionCancelled",
    "PermissionDecision",
    "PermissionOption",
    "PermissionOptionKind",
    "PermissionOutcome",
    "PermissionPolicy",
    "PermissionSelected",
    "PlanEntry",
    "PlanPriority",
    "PlanRemovedUpdate",
    "PlanSnapshot",
    "PlanStatus",
    "PlanStructuredUpdate",
    "PositionEncoding",
    "PromptCapabilities",
    "PromptInput",
    "PromptResponse",
    "RawTextAnswer",
    "RequestPermissionRequest",
    "RequestPermissionResponse",
    "ResourceLink",
    "RichPromptInput",
    "Role",
    "SessionCapabilities",
    "SessionConfigBoolean",
    "SessionConfigOption",
    "SessionConfigSelect",
    "SessionConfigSelectGroup",
    "SessionConfigSelectOption",
    "SessionInfo",
    "SessionInfoUpdate",
    "SessionMode",
    "SessionModeState",
    "SessionNotification",
    "SessionSetupState",
    "SessionStreamEvent",
    "SessionUpdate",
    "StopReason",
    "StreamStopEvent",
    "StreamUpdateEvent",
    "SubprocessACPDriver",
    "SubprocessJSONRPC",
    "TaskSolverACPSession",
    "TerminalExitStatus",
    "TerminalHandler",
    "TerminalOutputResponse",
    "TextContent",
    "TextResourceContents",
    "ToolCall",
    "ToolCallBlockContent",
    "ToolCallContent",
    "ToolCallDiff",
    "ToolCallLocation",
    "ToolCallProgress",
    "ToolCallStart",
    "ToolCallStatus",
    "ToolCallTerminal",
    "ToolCallUpdate",
    "ToolKind",
    "TurnAccumulator",
    "TurnStream",
    "UpdateCallback",
    "UsageUpdate",
    "UserMessageChunk",
    "acp_to_mcp_servers",
    "coerce_prompt_blocks",
    "config_option_from_wire",
    "content_block_from_wire",
    "create_acp_driver",
    "default_raw_task",
    "format_block_as_text",
    "load_capture_turns",
    "main",
    "make_default_permission_handlers",
    "mcp_server_from_wire",
    "mcp_servers_to_acp",
    "normalize_prompt_blocks",
    "resolve_permission",
    "serve_acp_stdio",
    "session_update_from_wire",
    "utf8_tail_truncate",
]


if __name__ == "__main__":
    raise SystemExit(main())
