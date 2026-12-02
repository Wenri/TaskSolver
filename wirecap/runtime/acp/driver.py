"""Unified ACP-superset driver, session, streaming turn handle, and subprocess client.

Every TaskSolver backend implements :class:`ACPBackendDriver` — either natively via
:class:`SubprocessACPDriver` (for ``agy acp`` and ``kimi acp``) or via rich protocol
adapters (for ``codex app-server``, ``claude`` SDK control protocol, and direct VLM
models). All four return the identical :class:`ACPSession`, :class:`TurnStream`, and
:class:`ACPTurnResult` surface while preserving backend-specific superset features
(authoritative ``wirecap`` JSONL turns, token/cost telemetry, mid-turn steering,
Antigravity ``PreInvocation`` system-message hooks, and ``CLIResponse`` compatibility).
"""

from __future__ import annotations

import asyncio
import json
import os
import queue
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, Self

from ...decode.turns import Usage, primary_turn, sum_usage
from ...types import Event, JSONObject, JSONValue, json_loads_object
from ..mcp import MCPServers
from .host import ACPClientHandlers, PermissionPolicy
from .jsonrpc import RequestId, SubprocessJSONRPC
from .schema import (
    ACPError,
    ACPMcpServer,
    ACPUsage,
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AvailableCommand,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    ContentBlock,
    CurrentModeUpdate,
    ErrorCode,
    Implementation,
    InitializeRequest,
    InitializeResponse,
    ListSessionsResponse,
    PlanEntry,
    PlanSnapshot,
    PromptInput,
    PromptResponse,
    SessionConfigOption,
    SessionInfo,
    SessionInfoUpdate,
    SessionModeState,
    SessionNotification,
    SessionSetupState,
    SessionUpdate,
    StopReason,
    TextContent,
    ToolCall,
    ToolCallProgress,
    ToolCallStart,
    UsageUpdate,
    mcp_servers_to_acp,
    normalize_prompt_blocks,
)


@dataclass
class ACPTurnResult:
    """Strict-superset turn result combining ACP v1 outputs and TaskSolver ``CLIResponse`` telemetry."""

    session_id: str
    stop_reason: StopReason = "end_turn"
    text: str = ""
    thoughts: str = ""
    updates: list[SessionUpdate] = field(default_factory=list)
    tool_calls: list[ToolCall] = field(default_factory=list)
    plan: list[PlanEntry] = field(default_factory=list)
    acp_usage: ACPUsage | None = None
    usage_update: UsageUpdate | None = None
    wire_usage: Usage | None = None
    total_cost_usd: float | None = None
    model: str | None = None
    mode: str | None = None
    workspace: str | None = None
    turns: list[Event] = field(default_factory=list)
    capture_path: str = ""
    exit_status: int | None = 0
    timed_out: bool = False
    raw_result: object = None
    meta: JSONObject | None = None

    @property
    def conversation_id(self) -> str:
        return self.session_id

    @property
    def explicit_reasoning_output(self) -> str:
        if self.thoughts:
            return self.thoughts
        parts = [
            r for t in self.turns
            if isinstance(r := t.get("reasoning"), str) and r
        ]
        return "\n\n".join(parts)

    @property
    def primary(self) -> Event | None:
        return primary_turn(self.turns)

    @property
    def usage(self) -> Usage:
        if self.wire_usage is not None:
            return self.wire_usage
        if self.turns:
            return sum_usage(self.turns)
        if self.acp_usage is not None:
            return self.acp_usage.to_wirecap_usage()
        if self.usage_update is not None:
            return Usage(total_tokens=self.usage_update.used)
        return Usage()

    @property
    def transcript(self) -> str:
        if self.updates:
            return "\n".join(json.dumps(u.to_wire(), ensure_ascii=False) for u in self.updates)
        return self.text

    def metadata(self) -> dict[str, object]:
        return {
            "result": self.text,
            "session_id": self.session_id,
            "conversation_id": self.session_id,
            "stop_reason": self.stop_reason,
            "model": self.model,
            "mode": self.mode,
            "workspace": self.workspace,
            "usage": self.usage,
            "acp_usage": self.acp_usage.to_wire() if self.acp_usage else None,
            "total_cost_usd": self.total_cost_usd if self.total_cost_usd is not None else (
                self.usage_update.cost.amount
                if (self.usage_update and self.usage_update.cost and self.usage_update.cost.currency == "USD")
                else None
            ),
            "explicit_reasoning_output": self.explicit_reasoning_output or None,
            "tool_calls": [tc.to_wire() for tc in self.tool_calls],
            "plan": [p.to_wire() for p in self.plan],
            "updates": [u.to_wire() for u in self.updates],
            "turns": self.turns,
            "capture_path": self.capture_path,
            "timed_out": self.timed_out,
            "exit_status": self.exit_status,
            "transcript": self.transcript,
            "meta": self.meta,
        }

    def __str__(self) -> str:
        return self.text


@dataclass(frozen=True)
class StreamUpdateEvent:
    notification: SessionNotification
    kind: Literal["session_update"] = "session_update"

    @property
    def update(self) -> SessionUpdate:
        return self.notification.update


@dataclass(frozen=True)
class StreamStopEvent:
    response: PromptResponse
    result: ACPTurnResult
    kind: Literal["stop"] = "stop"

    @property
    def stop_reason(self) -> StopReason:
        return self.response.stop_reason


type SessionStreamEvent = StreamUpdateEvent | StreamStopEvent


class TurnAccumulator:
    """Folds streamed :class:`SessionUpdate` items into text, thoughts, tool calls, plan & usage."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.updates: list[SessionUpdate] = []
        self._text_parts: list[str] = []
        self._thought_parts: list[str] = []
        self._tool_order: list[str] = []
        self._tools: dict[str, ToolCall] = {}
        self.plan: list[PlanEntry] = []
        self.usage_update: UsageUpdate | None = None

    def feed(self, update: SessionUpdate) -> None:
        self.updates.append(update)
        if isinstance(update, AgentMessageChunk):
            if isinstance(update.content, TextContent):
                self._text_parts.append(update.content.text)
        elif isinstance(update, AgentThoughtChunk):
            if isinstance(update.content, TextContent):
                self._thought_parts.append(update.content.text)
        elif isinstance(update, ToolCallStart):
            tc = ToolCall(
                tool_call_id=update.tool_call.tool_call_id,
                title=update.tool_call.title,
                name=update.tool_call.name,
                kind=update.tool_call.kind,
                status=update.tool_call.status,
                content=list(update.tool_call.content),
                locations=list(update.tool_call.locations),
                raw_input=update.tool_call.raw_input,
                raw_output=update.tool_call.raw_output,
                meta=update.tool_call.meta,
            )
            if tc.tool_call_id not in self._tools:
                self._tool_order.append(tc.tool_call_id)
            self._tools[tc.tool_call_id] = tc
        elif isinstance(update, ToolCallProgress):
            tcu = update.tool_call_update
            existing = self._tools.get(tcu.tool_call_id)
            if existing is None:
                existing = ToolCall(
                    tool_call_id=tcu.tool_call_id,
                    title=tcu.title or tcu.name or tcu.tool_call_id,
                )
                self._tool_order.append(tcu.tool_call_id)
                self._tools[tcu.tool_call_id] = existing
            existing.apply_update(tcu)
        elif isinstance(update, PlanSnapshot):
            self.plan = list(update.entries)
        elif isinstance(update, UsageUpdate):
            self.usage_update = update

    def build(
        self,
        response: PromptResponse,
        *,
        model: str | None = None,
        mode: str | None = None,
        workspace: str | None = None,
        turns: list[Event] | None = None,
        capture_path: str = "",
        wire_usage: Usage | None = None,
        total_cost_usd: float | None = None,
        exit_status: int | None = 0,
        timed_out: bool = False,
        raw_result: object = None,
        fallback_text: str = "",
    ) -> ACPTurnResult:
        assembled_text = "".join(self._text_parts) or fallback_text
        cost = total_cost_usd
        if cost is None and self.usage_update and self.usage_update.cost and self.usage_update.cost.currency == "USD":
            cost = self.usage_update.cost.amount
        return ACPTurnResult(
            session_id=self.session_id,
            stop_reason=response.stop_reason,
            text=assembled_text,
            thoughts="".join(self._thought_parts),
            updates=list(self.updates),
            tool_calls=[self._tools[tid] for tid in self._tool_order],
            plan=list(self.plan),
            acp_usage=response.usage,
            usage_update=self.usage_update,
            wire_usage=wire_usage,
            total_cost_usd=cost,
            model=model,
            mode=mode,
            workspace=workspace,
            turns=list(turns or []),
            capture_path=capture_path,
            exit_status=exit_status,
            timed_out=timed_out,
            raw_result=raw_result,
            meta=response.meta,
        )


class TurnStream:
    """Live stream of :class:`SessionStreamEvent` items for one active ``session/prompt`` turn.

    Supports both synchronous (``for ev in stream:``) and asynchronous (``async for ev in stream:``)
    iteration, mid-turn ``stream.cancel()``, ``stream.read_text()``, and ``stream.result()``.
    """

    def __init__(self, cancel_fn: Callable[[], None]) -> None:
        self._cancel_fn = cancel_fn
        self._queue: queue.Queue[SessionStreamEvent | BaseException] = queue.Queue()
        self._done = False
        self._final_result: ACPTurnResult | None = None
        self._error: BaseException | None = None

    def push_update(self, notification: SessionNotification) -> None:
        self._queue.put(StreamUpdateEvent(notification=notification))

    def finish(self, response: PromptResponse, result: ACPTurnResult) -> None:
        self._final_result = result
        self._queue.put(StreamStopEvent(response=response, result=result))

    def fail(self, exc: BaseException) -> None:
        self._error = exc
        self._queue.put(exc)

    def cancel(self) -> None:
        """Abort the active prompt turn cleanly (``session/cancel``)."""
        self._cancel_fn()

    def next_event(self, timeout: float | None = None) -> SessionStreamEvent | None:
        if self._done:
            if self._error is not None:
                raise self._error
            return None
        item = self._queue.get(timeout=timeout)
        if isinstance(item, BaseException):
            self._done = True
            raise item
        if item.kind == "stop":
            self._done = True
        return item

    def __iter__(self) -> Iterator[SessionStreamEvent]:
        while True:
            ev = self.next_event()
            if ev is None:
                break
            yield ev
            if ev.kind == "stop":
                break

    async def __aiter__(self) -> AsyncIterator[SessionStreamEvent]:
        loop = asyncio.get_running_loop()
        while True:
            ev = await loop.run_in_executor(None, self.next_event)
            if ev is None:
                break
            yield ev
            if ev.kind == "stop":
                break

    def result(self, timeout: float | None = None) -> ACPTurnResult:
        """Drain remaining events and return the completed :class:`ACPTurnResult`."""
        deadline = None if timeout is None else (time.monotonic() + timeout)
        while not self._done:
            rem = None if deadline is None else max(0.0, deadline - time.monotonic())
            if rem == 0.0:
                self.cancel()
                raise TimeoutError(f"ACP turn stream timed out after {timeout}s")
            try:
                _ = self.next_event(timeout=rem)
            except queue.Empty as exc:
                self.cancel()
                raise TimeoutError(f"ACP turn stream timed out after {timeout}s") from exc
        if self._error is not None:
            raise self._error
        assert self._final_result is not None
        return self._final_result

    def read_text(self, timeout: float | None = None) -> str:
        """Drain the stream and return the concatenated assistant message text."""
        return self.result(timeout=timeout).text


class ACPBackendDriver(ABC):
    """Uniform ACP-superset driver contract implemented by all TaskSolver backends."""

    backend_name: str = "acp"

    def __init__(self, *, handlers: ACPClientHandlers | None = None, timeout: float = 300.0) -> None:
        self.handlers = handlers or ACPClientHandlers.local_defaults()
        self.timeout = timeout
        self._init_response: InitializeResponse | None = None
        self._sessions: dict[str, ACPSession] = {}
        self._sessions_lock = threading.Lock()
        self._closed = False

    @property
    def capabilities(self) -> AgentCapabilities:
        init = self.initialize()
        return init.agent_capabilities

    @property
    def agent_info(self) -> Implementation | None:
        return self.initialize().agent_info

    def _register_session(self, session: ACPSession) -> ACPSession:
        with self._sessions_lock:
            self._sessions[session.session_id] = session
        return session

    def _unregister_session(self, session_id: str) -> None:
        with self._sessions_lock:
            _ = self._sessions.pop(session_id, None)

    def _route_session_notification(self, notification: SessionNotification) -> None:
        with self._sessions_lock:
            session = self._sessions.get(notification.session_id)
        if session is not None:
            session._on_notification(notification)
        if self.handlers.on_update is not None:
            self.handlers.on_update(notification)

    @abstractmethod
    def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse: ...

    def authenticate(self, method_id: str, *, meta: JSONObject | None = None) -> JSONObject:
        _ = (method_id, meta)
        raise ACPError.method_not_found("authenticate")

    def logout(self, *, meta: JSONObject | None = None) -> JSONObject:
        _ = meta
        raise ACPError.method_not_found("logout")

    @abstractmethod
    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState: ...

    @staticmethod
    def _abs_path(p: str | os.PathLike[str] | None) -> str:
        return str(Path(p).resolve()) if p is not None else os.getcwd()

    def new_session(
        self,
        cwd: str | os.PathLike[str] | None = None,
        *,
        additional_directories: Sequence[str | os.PathLike[str]] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        mode: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        meta: JSONObject | None = None,
    ) -> ACPSession:
        _ = self.initialize()
        abs_cwd = self._abs_path(cwd)
        abs_dirs = [self._abs_path(d) for d in additional_directories]
        acp_mcps = self._coerce_mcp_list(mcp_servers)
        setup = self._create_session(
            abs_cwd,
            additional_directories=abs_dirs,
            mcp_servers=acp_mcps,
            meta=meta,
        )
        session = self._register_session(ACPSession(self, setup, cwd=abs_cwd, additional_directories=abs_dirs))
        if mode is not None:
            session.set_mode(mode)
        if model is not None:
            session.set_model(model)
        if effort is not None:
            session.set_effort(effort)
        return session

    def _load_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> tuple[SessionSetupState, list[SessionUpdate]]:
        _ = (session_id, cwd, additional_directories, mcp_servers, meta)
        raise ACPError.method_not_found("session/load")

    def load_session(
        self,
        session_id: str,
        cwd: str | os.PathLike[str] | None = None,
        *,
        additional_directories: Sequence[str | os.PathLike[str]] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> ACPSession:
        _ = self.initialize()
        abs_cwd = self._abs_path(cwd)
        abs_dirs = [self._abs_path(d) for d in additional_directories]
        acp_mcps = self._coerce_mcp_list(mcp_servers)
        setup, replayed = self._load_session_raw(
            session_id, abs_cwd, additional_directories=abs_dirs, mcp_servers=acp_mcps, meta=meta
        )
        session = ACPSession(
            self,
            setup,
            cwd=abs_cwd,
            additional_directories=abs_dirs,
            replayed_updates=replayed,
        )
        return self._register_session(session)

    def _resume_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        setup, _ = self._load_session_raw(
            session_id,
            cwd,
            additional_directories=additional_directories,
            mcp_servers=mcp_servers or (),
            meta=meta,
        )
        return setup

    def resume_session(
        self,
        session_id: str,
        cwd: str | os.PathLike[str] | None = None,
        *,
        additional_directories: Sequence[str | os.PathLike[str]] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> ACPSession:
        _ = self.initialize()
        abs_cwd = self._abs_path(cwd)
        abs_dirs = [self._abs_path(d) for d in additional_directories]
        acp_mcps = None if mcp_servers is None else self._coerce_mcp_list(mcp_servers)
        setup = self._resume_session_raw(
            session_id, abs_cwd, additional_directories=abs_dirs, mcp_servers=acp_mcps, meta=meta
        )
        return self._register_session(ACPSession(self, setup, cwd=abs_cwd, additional_directories=abs_dirs))

    def list_sessions(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        cursor: str | None = None,
        meta: JSONObject | None = None,
    ) -> ListSessionsResponse:
        _ = (cwd, cursor, meta)
        raise ACPError.method_not_found("session/list")

    def _fork_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = (session_id, cwd, additional_directories, mcp_servers, meta)
        raise ACPError.method_not_found("session/fork")

    def fork_session(
        self,
        session_id: str,
        cwd: str | os.PathLike[str] | None = None,
        *,
        additional_directories: Sequence[str | os.PathLike[str]] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> ACPSession:
        _ = self.initialize()
        abs_cwd = self._abs_path(cwd)
        abs_dirs = [self._abs_path(d) for d in additional_directories]
        acp_mcps = None if mcp_servers is None else self._coerce_mcp_list(mcp_servers)
        setup = self._fork_session_raw(
            session_id, abs_cwd, additional_directories=abs_dirs, mcp_servers=acp_mcps, meta=meta
        )
        return self._register_session(ACPSession(self, setup, cwd=abs_cwd, additional_directories=abs_dirs))

    def close_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self._unregister_session(session_id)

    def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self._unregister_session(session_id)
        raise ACPError.method_not_found("session/delete")

    @abstractmethod
    def start_prompt_stream(
        self,
        session: ACPSession,
        blocks: Sequence[ContentBlock],
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream: ...

    @abstractmethod
    def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None: ...

    def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
        _ = (session_id, mode_id, meta)
        raise ACPError.method_not_found("session/set_mode")

    def set_session_model(self, session_id: str, model_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        _ = self.set_session_config_option(session_id, "model", model_id)

    def set_session_config_option(
        self,
        session_id: str,
        config_id: str,
        value: str | bool,
        *,
        meta: JSONObject | None = None,
    ) -> tuple[SessionConfigOption, ...]:
        _ = (session_id, config_id, value, meta)
        raise ACPError.method_not_found("session/set_config_option")

    def steer_session(self, session_id: str, prompt: PromptInput) -> None:
        _ = (session_id, prompt)
        raise ACPError.method_not_found("turn/steer")

    def send_system_message(self, session_id: str, text: str) -> str:
        _ = (session_id, text)
        raise ACPError.method_not_found("system/message")

    def ext_request(self, method: str, params: Mapping[str, JSONValue] | None = None) -> JSONValue:
        _ = params
        raise ACPError.method_not_found(method)

    def ext_notify(self, method: str, params: Mapping[str, JSONValue] | None = None) -> None:
        _ = (method, params)

    @staticmethod
    def _coerce_mcp_list(mcp_servers: MCPServers | Sequence[ACPMcpServer] | None) -> list[ACPMcpServer]:
        if mcp_servers is None:
            return []
        if isinstance(mcp_servers, Mapping):
            return mcp_servers_to_acp(mcp_servers)
        return list(mcp_servers)

    def close(self) -> None:
        self._closed = True
        self.handlers.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class ACPSession:
    """Active multi-turn ACP-superset session handle."""

    def __init__(
        self,
        driver: ACPBackendDriver,
        setup: SessionSetupState,
        *,
        cwd: str,
        additional_directories: Sequence[str] = (),
        replayed_updates: Sequence[SessionUpdate] = (),
    ) -> None:
        self._driver = driver
        self._session_id = setup.session_id
        self.cwd = cwd
        self.additional_directories: tuple[str, ...] = tuple(additional_directories)
        self.modes: SessionModeState | None = setup.modes
        self.config_options: tuple[SessionConfigOption, ...] = setup.config_options
        self.available_commands: tuple[AvailableCommand, ...] = ()
        self.plan: tuple[PlanEntry, ...] = ()
        self.title: str | None = None
        self.updated_at: str | None = None
        self.meta: JSONObject | None = setup.meta
        self.replayed_updates: list[SessionUpdate] = list(replayed_updates)
        self._turns_history: list[ACPTurnResult] = []
        self._active_stream: TurnStream | None = None
        self._lock = threading.Lock()
        self._closed = False
        self._owns_driver: bool = False

    @property
    def driver(self) -> ACPBackendDriver:
        return self._driver

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def conversation_id(self) -> str:
        return self._session_id

    @property
    def workspace(self) -> str:
        return self.cwd

    @property
    def current_mode(self) -> str | None:
        if self.modes is not None:
            return self.modes.current_mode_id
        for opt in self.config_options:
            if (opt.id == "mode" or opt.category == "mode") and isinstance(opt.current_value, str):
                return opt.current_value
        return None

    @property
    def current_model(self) -> str | None:
        for opt in self.config_options:
            if (opt.id == "model" or opt.category == "model") and isinstance(opt.current_value, str):
                return opt.current_value
        return None

    @property
    def session_info(self) -> SessionInfo:
        return SessionInfo(
            session_id=self._session_id,
            cwd=self.cwd,
            additional_directories=self.additional_directories,
            title=self.title,
            updated_at=self.updated_at,
            meta=self.meta,
        )

    def _on_notification(self, notification: SessionNotification) -> None:
        upd = notification.update
        if isinstance(upd, CurrentModeUpdate):
            if self.modes is not None:
                self.modes = SessionModeState(
                    current_mode_id=upd.current_mode_id,
                    available_modes=self.modes.available_modes,
                    meta=self.modes.meta,
                )
        elif isinstance(upd, ConfigOptionUpdate):
            self.config_options = upd.config_options
        elif isinstance(upd, AvailableCommandsUpdate):
            self.available_commands = upd.available_commands
        elif isinstance(upd, PlanSnapshot):
            self.plan = upd.entries
        elif isinstance(upd, SessionInfoUpdate):
            if upd.title is not None:
                self.title = upd.title
            if upd.updated_at is not None:
                self.updated_at = upd.updated_at

        with self._lock:
            stream = self._active_stream
        if stream is not None:
            stream.push_update(notification)

    def prompt_stream(
        self,
        prompt: PromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        if self._closed:
            raise RuntimeError(f"ACPSession {self._session_id!r} is closed")
        blocks = normalize_prompt_blocks(prompt)
        return self._driver.start_prompt_stream(
            self,
            blocks,
            timeout=self._driver.timeout if timeout is None else timeout,
            meta=meta,
        )

    def prompt(
        self,
        prompt: PromptInput,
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
        prompt: PromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> ACPTurnResult:
        """TaskSolver session alias for :meth:`prompt`."""
        return self.prompt(prompt, timeout=timeout, meta=meta)

    async def prompt_async(
        self,
        prompt: PromptInput,
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> ACPTurnResult:
        stream = self.prompt_stream(prompt, timeout=timeout, meta=meta)
        try:
            async for _ in stream:
                pass
        except asyncio.CancelledError:
            stream.cancel()
            raise
        res = stream.result()
        self._turns_history.append(res)
        return res

    def cancel(self, *, meta: JSONObject | None = None) -> None:
        self._driver.cancel_session(self._session_id, meta=meta)

    def set_mode(self, mode_id: str, *, meta: JSONObject | None = None) -> None:
        self._driver.set_session_mode(self._session_id, mode_id, meta=meta)
        if self.modes is not None:
            self.modes = SessionModeState(
                current_mode_id=mode_id,
                available_modes=self.modes.available_modes,
                meta=self.modes.meta,
            )

    def set_model(self, model_id: str, *, meta: JSONObject | None = None) -> None:
        self._driver.set_session_model(self._session_id, model_id, meta=meta)

    def set_effort(self, effort: str, *, meta: JSONObject | None = None) -> None:
        for candidate in ("thinking", "thought_level", "effort"):
            for opt in self.config_options:
                if opt.id == candidate or opt.category == "thought_level":
                    _ = self.set_config_option(opt.id, effort, meta=meta)
                    return
        _ = self.set_config_option("thinking", effort, meta=meta)

    def set_config_option(
        self,
        config_id: str,
        value: str | bool,
        *,
        meta: JSONObject | None = None,
    ) -> tuple[SessionConfigOption, ...]:
        updated = self._driver.set_session_config_option(self._session_id, config_id, value, meta=meta)
        if updated:
            self.config_options = updated
        return self.config_options

    def fork(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        additional_directories: Sequence[str | os.PathLike[str]] | None = None,
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> ACPSession:
        return self._driver.fork_session(
            self._session_id,
            cwd or self.cwd,
            additional_directories=additional_directories if additional_directories is not None else self.additional_directories,
            mcp_servers=mcp_servers,
            meta=meta,
        )

    def steer(self, prompt: PromptInput) -> None:
        self._driver.steer_session(self._session_id, prompt)

    def send_system_message(self, text: str) -> str:
        return self._driver.send_system_message(self._session_id, text)

    def ext_request(self, method: str, params: Mapping[str, JSONValue] | None = None) -> JSONValue:
        return self._driver.ext_request(method, params)

    def ext_notify(self, method: str, params: Mapping[str, JSONValue] | None = None) -> None:
        self._driver.ext_notify(method, params)

    def history(self) -> list[ACPTurnResult]:
        return list(self._turns_history)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._driver.close_session(self._session_id)
        except ACPError:
            pass
        if self._owns_driver:
            self._driver.close()

    def delete(self) -> None:
        self._closed = True
        try:
            self._driver.delete_session(self._session_id)
        finally:
            if self._owns_driver:
                self._driver.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        self.close()


def load_capture_turns(path: str, kind_filter: str | None = None) -> list[Event]:
    """Read decoded ``*_turn`` JSONL events from a ``wirecap`` capture file."""
    turns: list[Event] = []
    if not path or not os.path.isfile(path):
        return turns
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if "_turn" not in line:
                    continue
                try:
                    obj: Event = dict(json_loads_object(line))
                except ValueError:
                    continue
                kind = obj.get("kind")
                if isinstance(kind, str) and kind.endswith("_turn"):
                    if kind_filter is None or kind == kind_filter:
                        turns.append(obj)
    except OSError:
        pass
    return turns


class SubprocessACPDriver(ACPBackendDriver):
    """Drives a native ACP v1 stdio agent subprocess (``agy acp``, ``kimi acp``, or custom ACP server)."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        handlers: ACPClientHandlers | None = None,
        timeout: float = 300.0,
        capture_path: str = "",
        capture_turn_kind: str | None = None,
        client_info: Implementation | None = None,
        backend_name: str = "acp",
    ) -> None:
        super().__init__(handlers=handlers, timeout=timeout)
        self.backend_name = backend_name
        self.capture_path = capture_path
        self._capture_turn_kind = capture_turn_kind
        self._capture_seen = 0
        self._client_info = client_info or Implementation(name="tasksolver", version="0.1.21", title="TaskSolver ACP")
        self._active_cancel_events: dict[str, threading.Event] = {}
        self._proc = SubprocessJSONRPC(
            argv,
            cwd=cwd,
            env=env,
            on_request=self._on_inbound_request,
            on_notification=self._on_inbound_notification,
            name=f"acp-{backend_name}",
        )

    def _on_inbound_request(
        self,
        method: str,
        params: JSONObject,
        cancel_ev: threading.Event,
        _req_id: RequestId,
    ) -> JSONValue:
        sid = params.get("sessionId")
        turn_cancel = self._active_cancel_events.get(sid) if isinstance(sid, str) else None
        effective_cancel = cancel_ev
        if turn_cancel is not None and turn_cancel.is_set():
            effective_cancel.set()
        return self.handlers.dispatch_request(method, params, cancelled=effective_cancel)

    def _on_inbound_notification(self, method: str, params: JSONObject) -> None:
        if method == "session/update":
            self._route_session_notification(SessionNotification.from_wire(params))
            return
        self.handlers.dispatch_notification(method, params)

    def _rpc_dict(
        self,
        method: str,
        params: Mapping[str, JSONValue] | None = None,
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> JSONObject:
        res = self._proc.peer.request(
            method,
            params,
            timeout=self.timeout if timeout is None else timeout,
            cancel_event=cancel_event,
        )
        return dict(res) if isinstance(res, dict) else {}

    def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse:
        if self._init_response is not None and request is None:
            return self._init_response
        req = request or InitializeRequest(
            protocol_version=1,
            client_capabilities=self.handlers.capabilities(),
            client_info=self._client_info,
        )
        raw = self._rpc_dict("initialize", req.to_wire())
        resp = InitializeResponse.from_wire(raw)
        if self._init_response is None:
            self._init_response = resp
        return resp

    def authenticate(self, method_id: str, *, meta: JSONObject | None = None) -> JSONObject:
        payload: JSONObject = {"methodId": method_id}
        if meta is not None:
            payload["_meta"] = dict(meta)
        return self._rpc_dict("authenticate", payload)

    def logout(self, *, meta: JSONObject | None = None) -> JSONObject:
        payload: JSONObject = {"_meta": dict(meta)} if meta is not None else {}
        return self._rpc_dict("logout", payload)

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        params: JSONObject = {
            "cwd": cwd,
            "mcpServers": [m.to_wire() for m in mcp_servers],
        }
        if additional_directories:
            params["additionalDirectories"] = list(additional_directories)
        if meta is not None:
            params["_meta"] = dict(meta)
        raw = self._rpc_dict("session/new", params)
        return SessionSetupState.from_wire(raw)

    def _load_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> tuple[SessionSetupState, list[SessionUpdate]]:
        params: JSONObject = {
            "sessionId": session_id,
            "cwd": cwd,
            "mcpServers": [m.to_wire() for m in mcp_servers],
        }
        if additional_directories:
            params["additionalDirectories"] = list(additional_directories)
        if meta is not None:
            params["_meta"] = dict(meta)
        replayed: list[SessionUpdate] = []
        temp_session = ACPSession(
            self,
            SessionSetupState(session_id=session_id),
            cwd=cwd,
            additional_directories=additional_directories,
        )
        temp_stream = TurnStream(lambda: None)
        temp_session._active_stream = temp_stream
        _ = self._register_session(temp_session)
        try:
            raw = self._rpc_dict("session/load", params)
        finally:
            temp_session._active_stream = None
            self._unregister_session(session_id)
        while not temp_stream._queue.empty():
            ev = temp_stream._queue.get_nowait()
            if isinstance(ev, StreamUpdateEvent):
                replayed.append(ev.update)
        return SessionSetupState.from_wire(raw, fallback_session_id=session_id), replayed

    def _resume_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        if not self.capabilities.session_capabilities.resume:
            setup, _ = self._load_session_raw(
                session_id,
                cwd,
                additional_directories=additional_directories,
                mcp_servers=mcp_servers or (),
                meta=meta,
            )
            return setup
        params: JSONObject = {"sessionId": session_id, "cwd": cwd}
        if additional_directories:
            params["additionalDirectories"] = list(additional_directories)
        if mcp_servers is not None:
            params["mcpServers"] = [m.to_wire() for m in mcp_servers]
        if meta is not None:
            params["_meta"] = dict(meta)
        raw = self._rpc_dict("session/resume", params)
        return SessionSetupState.from_wire(raw, fallback_session_id=session_id)

    def list_sessions(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        cursor: str | None = None,
        meta: JSONObject | None = None,
    ) -> ListSessionsResponse:
        params: JSONObject = {}
        if cwd is not None:
            params["cwd"] = self._abs_path(cwd)
        if cursor is not None:
            params["cursor"] = cursor
        if meta is not None:
            params["_meta"] = dict(meta)
        raw = self._rpc_dict("session/list", params)
        return ListSessionsResponse.from_wire(raw)

    def _fork_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        params: JSONObject = {"sessionId": session_id, "cwd": cwd}
        if additional_directories:
            params["additionalDirectories"] = list(additional_directories)
        if mcp_servers is not None:
            params["mcpServers"] = [m.to_wire() for m in mcp_servers]
        if meta is not None:
            params["_meta"] = dict(meta)
        raw = self._rpc_dict("session/fork", params)
        return SessionSetupState.from_wire(raw)

    def close_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        self._unregister_session(session_id)
        if self.capabilities.session_capabilities.close:
            params: JSONObject = {"sessionId": session_id}
            if meta is not None:
                params["_meta"] = dict(meta)
            _ = self._rpc_dict("session/close", params)

    def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        self._unregister_session(session_id)
        params: JSONObject = {"sessionId": session_id}
        if meta is not None:
            params["_meta"] = dict(meta)
        _ = self._rpc_dict("session/delete", params)

    def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
        params: JSONObject = {"sessionId": session_id, "modeId": mode_id}
        if meta is not None:
            params["_meta"] = dict(meta)
        _ = self._rpc_dict("session/set_mode", params)

    def set_session_model(self, session_id: str, model_id: str, *, meta: JSONObject | None = None) -> None:
        from .schema import SessionConfigSelect, SessionConfigSelectGroup

        with self._sessions_lock:
            sess = self._sessions.get(session_id)
        if sess is not None:
            for opt in sess.config_options:
                if opt.id == "model" or opt.category == "model":
                    chosen = model_id
                    if isinstance(opt, SessionConfigSelect):
                        all_vals: list[str] = []
                        for item in opt.options:
                            if isinstance(item, SessionConfigSelectGroup):
                                all_vals.extend(sub.value for sub in item.options)
                            else:
                                all_vals.append(item.value)
                        if model_id not in all_vals:
                            for candidate in all_vals:
                                if candidate.endswith(f"/{model_id}") or candidate.endswith(f":{model_id}"):
                                    chosen = candidate
                                    break
                    _ = self.set_session_config_option(session_id, opt.id, chosen, meta=meta)
                    return
        params: JSONObject = {"sessionId": session_id, "modelId": model_id}
        if meta is not None:
            params["_meta"] = dict(meta)
        _ = self._rpc_dict("session/set_model", params)

    def set_session_config_option(
        self,
        session_id: str,
        config_id: str,
        value: str | bool,
        *,
        meta: JSONObject | None = None,
    ) -> tuple[SessionConfigOption, ...]:
        params: JSONObject = {"sessionId": session_id, "configId": config_id, "value": value}
        if isinstance(value, bool):
            params["type"] = "boolean"
        if meta is not None:
            params["_meta"] = dict(meta)
        raw = self._rpc_dict("session/set_config_option", params)
        setup = SessionSetupState.from_wire(raw, fallback_session_id=session_id)
        return setup.config_options

    def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        ev = self._active_cancel_events.get(session_id)
        if ev is not None:
            ev.set()
        params: JSONObject = {"sessionId": session_id}
        if meta is not None:
            params["_meta"] = dict(meta)
        self._proc.peer.notify("session/cancel", params)

    def start_prompt_stream(
        self,
        session: ACPSession,
        blocks: Sequence[ContentBlock],
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        cancel_ev = threading.Event()
        self._active_cancel_events[session.session_id] = cancel_ev
        acc = TurnAccumulator(session.session_id)

        class _HookedStream(TurnStream):
            def push_update(self, notification: SessionNotification) -> None:
                acc.feed(notification.update)
                super().push_update(notification)

        stream: Final = _HookedStream(lambda: self.cancel_session(session.session_id))
        with session._lock:
            if session._active_stream is not None:
                raise RuntimeError(f"Session {session.session_id!r} already has an active prompt turn")
            session._active_stream = stream

        params: JSONObject = {
            "sessionId": session.session_id,
            "prompt": [b.to_wire() for b in blocks],
        }
        if meta is not None:
            params["_meta"] = dict(meta)

        def _worker() -> None:
            try:
                raw = self._rpc_dict(
                    "session/prompt",
                    params,
                    timeout=timeout,
                    cancel_event=cancel_ev,
                )
                resp = PromptResponse.from_wire(raw)
                turns = self._slice_capture_turns()
                model_name = session.current_model
                if turns:
                    p = primary_turn(turns)
                    if p and isinstance(p.get("model"), str):
                        model_name = str(p["model"])
                result = acc.build(
                    resp,
                    model=model_name,
                    mode=session.current_mode,
                    workspace=session.cwd,
                    turns=turns,
                    capture_path=self.capture_path,
                    exit_status=self._proc.exit_status or 0,
                )
                stream.finish(resp, result)
            except ACPError as exc:
                if exc.code == ErrorCode.REQUEST_CANCELLED or cancel_ev.is_set():
                    resp = PromptResponse(stop_reason="cancelled")
                    turns = self._slice_capture_turns()
                    result = acc.build(
                        resp,
                        model=session.current_model,
                        mode=session.current_mode,
                        workspace=session.cwd,
                        turns=turns,
                        capture_path=self.capture_path,
                        exit_status=self._proc.exit_status or 0,
                    )
                    stream.finish(resp, result)
                else:
                    stream.fail(exc)
            except BaseException as exc:
                stream.fail(exc)
            finally:
                with session._lock:
                    if session._active_stream is stream:
                        session._active_stream = None
                _ = self._active_cancel_events.pop(session.session_id, None)

        threading.Thread(target=_worker, name=f"acp-turn-{session.session_id[:8]}", daemon=True).start()
        return stream

    def _slice_capture_turns(self) -> list[Event]:
        if not self.capture_path:
            return []
        until = time.monotonic() + 0.15
        turns: list[Event] = []
        while True:
            all_turns = load_capture_turns(self.capture_path, self._capture_turn_kind)
            turns = all_turns[self._capture_seen:]
            if turns or time.monotonic() >= until:
                self._capture_seen = len(all_turns)
                return turns
            time.sleep(0.01)

    def ext_request(self, method: str, params: Mapping[str, JSONValue] | None = None) -> JSONValue:
        return self._proc.peer.request(method, params, timeout=self.timeout)

    def ext_notify(self, method: str, params: Mapping[str, JSONValue] | None = None) -> None:
        self._proc.peer.notify(method, params)

    def close(self) -> None:
        super().close()
        _ = self._proc.close()


def make_default_permission_handlers(
    *,
    workspace: str | os.PathLike[str] | None = None,
    permission_policy: PermissionPolicy = "allow_once",
    allow_write: bool = True,
    enable_terminal: bool = True,
) -> ACPClientHandlers:
    return ACPClientHandlers.local_defaults(
        workspace=workspace,
        allow_write=allow_write,
        enable_terminal=enable_terminal,
        permission_policy=permission_policy,
    )
