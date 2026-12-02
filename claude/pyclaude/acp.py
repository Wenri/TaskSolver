"""ACP v1 + superset driver adapting TaskSolver's bundled Claude Agent SDK & ``wirecap`` capture.

Runs a dedicated background ``asyncio`` loop with one persistent ``ClaudeSDKClient`` actor task
per open session (satisfying AnyIO's single-task cancel-scope invariant), translating live
``StreamEvent`` deltas, tool calls, ``TodoWrite`` plans, slash commands, ``can_use_tool``
permissions, ``AskUserQuestion`` elicitations, ``interrupt`` cancellations, and transcript
store operations (``list``, ``load`` replay, ``resume``, ``fork``, ``delete``) onto ACP v1.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from concurrent.futures import Future as ThreadFuture
from dataclasses import dataclass, field
from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import threading
import time
import uuid
from typing import Final, Literal, cast

from wirecap.decode.turns import Usage
from wirecap.runtime.acp import (
    ACPBackendDriver,
    ACPClientHandlers,
    ACPError,
    ACPMcpServer,
    ACPSession,
    ACPUsage,
    AgentCapabilities,
    AgentMessageChunk,
    AgentThoughtChunk,
    AuthEnvVar,
    AuthMethod,
    AvailableCommand,
    AvailableCommandsUpdate,
    ConfigOptionUpdate,
    ContentBlock,
    Cost,
    CurrentModeUpdate,
    ElicitationRequest,
    ErrorCode,
    ImageContent,
    Implementation,
    InitializeRequest,
    InitializeResponse,
    ListSessionsResponse,
    McpCapabilities,
    PermissionOption,
    PermissionPolicy,
    PermissionSelected,
    PlanEntry,
    PlanSnapshot,
    PromptCapabilities,
    PromptResponse,
    RequestPermissionRequest,
    SessionCapabilities,
    SessionConfigOption,
    SessionConfigSelect,
    SessionConfigSelectOption,
    SessionInfo,
    SessionMode,
    SessionModeState,
    SessionNotification,
    SessionSetupState,
    SessionUpdate,
    StopReason,
    TextContent,
    ToolCall,
    ToolCallBlockContent,
    ToolCallDiff,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallUpdate,
    ToolKind,
    TurnAccumulator,
    TurnStream,
    UsageUpdate,
    UserMessageChunk,
    acp_to_mcp_servers,
    format_block_as_text,
    load_capture_turns,
    mcp_servers_to_acp,
    resolve_permission,
)
from wirecap.types import Event, JSONObject, JSONValue

from . import client as _client_mod
from ._env import WIRE_NODE_ADDON, bundled_cli, linked_env
from .client import PARENT_SESSION_ENV, _tool_names
from .types import (
    ACPSDK,
    ACPSDKClient,
    MCPServers,
    SDKToolPermissionContext,
    Tools,
)

_CLAUDE_MODES: Final[tuple[SessionMode, ...]] = (
    SessionMode("default", "Default", "Prompt via ACP before dangerous tool execution."),
    SessionMode("acceptEdits", "Accept Edits", "Automatically allow file edit tools."),
    SessionMode("plan", "Plan", "Read-only planning mode without tool execution."),
    SessionMode("dontAsk", "Don't Ask", "Deny any tool call not pre-approved."),
    SessionMode("auto", "Auto Classifier", "Use Claude's classifier for tool approvals."),
    SessionMode("bypassPermissions", "Bypass Permissions", "Allow all tool executions without prompting."),
)

_EFFORT_OPTIONS: Final[tuple[SessionConfigSelectOption, ...]] = (
    SessionConfigSelectOption("low", "Low"),
    SessionConfigSelectOption("medium", "Medium"),
    SessionConfigSelectOption("high", "High"),
    SessionConfigSelectOption("xhigh", "Extra High"),
    SessionConfigSelectOption("max", "Max"),
)


def _normalize_claude_mode(mode_id: str) -> str:
    alias_map = {
        "yolo": "bypassPermissions",
        "bypass": "bypassPermissions",
        "read-only": "plan",
        "ask": "default",
    }
    mapped = alias_map.get(mode_id, mode_id)
    valid = {m.id for m in _CLAUDE_MODES}
    return mapped if mapped in valid else "default"


def _tool_kind(name: str) -> ToolKind:
    low = name.lower()
    if name in ("Read", "NotebookRead") or "read" in low:
        return "read"
    if name in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        return "edit"
    if name in ("Glob", "Grep", "ToolSearch") or "search" in low:
        return "search"
    if name in ("Bash", "TaskOutput", "TaskStop"):
        return "execute"
    if name in ("WebFetch", "WebSearch"):
        return "fetch"
    if name == "TodoWrite":
        return "think"
    return "other"


def _sanitize_json_val(value: object) -> JSONValue:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        mapped = cast(Mapping[object, object], value)
        return {str(k): _sanitize_json_val(v) for k, v in mapped.items()}
    if isinstance(value, (list, tuple)):
        seq = cast(Sequence[object], value)
        return [_sanitize_json_val(v) for v in seq]
    return str(value)


def _claude_tool_to_call(
    tool_id: str,
    name: str,
    raw_in: Mapping[str, JSONValue],
    *,
    status: Literal["pending", "in_progress", "completed", "failed"] = "in_progress",
) -> ToolCall:
    kind = _tool_kind(name)
    locs: list[ToolCallLocation] = []
    diffs: list[ToolCallDiff] = []
    fp = raw_in.get("file_path") or raw_in.get("path") or raw_in.get("notebook_path")
    if isinstance(fp, str) and fp:
        line_val = raw_in.get("offset")
        line_num = line_val if isinstance(line_val, int) and not isinstance(line_val, bool) else None
        locs.append(ToolCallLocation(path=fp, line=line_num))
        if name in ("Edit", "Write"):
            old_s = raw_in.get("old_string")
            new_s = raw_in.get("new_string") if name == "Edit" else raw_in.get("content")
            if isinstance(new_s, str):
                diffs.append(
                    ToolCallDiff(
                        path=fp,
                        old_text=old_s if isinstance(old_s, str) else None,
                        new_text=new_s,
                    )
                )
    title = name
    if name == "Bash" and isinstance(raw_in.get("command"), str):
        title = str(raw_in["command"])
    elif isinstance(fp, str) and fp:
        title = f"{name} {fp}"
    return ToolCall(
        tool_call_id=tool_id,
        title=title,
        name=name,
        kind=kind,
        status=status,
        content=list(diffs),
        locations=locs,
        raw_input=dict(raw_in),
    )


def _todo_entries(raw_in: Mapping[str, JSONValue]) -> tuple[PlanEntry, ...] | None:
    todos = raw_in.get("todos")
    if not isinstance(todos, list):
        return None
    entries: list[PlanEntry] = []
    for item in todos:
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content:
            continue
        st_raw = str(item.get("status") or "pending")
        status: Literal["pending", "in_progress", "completed"] = (
            "completed" if st_raw == "completed"
            else ("in_progress" if st_raw == "in_progress" else "pending")
        )
        prio_raw = str(item.get("priority") or "medium")
        prio: Literal["high", "medium", "low"] = (
            "high" if prio_raw == "high" else ("low" if prio_raw == "low" else "medium")
        )
        entries.append(PlanEntry(content=content, priority=prio, status=status))
    return tuple(entries) if entries else None


@dataclass
class _ActorCommand:
    kind: Literal["prompt", "set_mode", "set_model", "stop"]
    done: ThreadFuture[None]
    arg: str | None = None
    session: ACPSession | None = None
    blocks: Sequence[ContentBlock] = ()
    stream: TurnStream | None = None
    acc: TurnAccumulator | None = None
    timeout: float = 300.0


@dataclass
class _ClaudeSessionState:
    session_id: str
    is_resumed: bool
    cwd: str
    additional_directories: tuple[str, ...]
    mcp_servers: tuple[ACPMcpServer, ...]
    mode: str
    model: str | None
    effort: str | None
    thinking: JSONObject | None
    cancelled: bool = False
    cancel_event: threading.Event = field(default_factory=threading.Event)
    commands_emitted: bool = False
    live_client: ACPSDKClient | None = None
    actor_task: asyncio.Task[None] | None = None
    cmd_queue: asyncio.Queue[_ActorCommand] | None = None


class ClaudeACPDriver(ACPBackendDriver):
    """ACP-superset driver backed by ``claude_agent_sdk`` persistent session actors."""

    backend_name = "claude"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        timeout: float = 300.0,
        mcp_servers: MCPServers | None = None,
        tools: Tools = None,
        allowed_tools: Tools = None,
        permission_mode: str = "default",
        extra_env: Mapping[str, str] | None = None,
        sdk_options: Mapping[str, object] | None = None,
        thinking: JSONObject | None = None,
        effort: str | None = None,
        system_prompt: str | None = None,
        capture: bool | str | os.PathLike[str] = True,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy = "allow_once",
    ) -> None:
        ws = str(Path(workspace).resolve()) if workspace is not None else os.getcwd()
        eff_handlers = handlers or ACPClientHandlers.local_defaults(
            workspace=ws,
            permission_policy=permission_policy,
        )
        super().__init__(handlers=eff_handlers, timeout=timeout)
        self.workspace = ws
        self._api_key = api_key
        self._default_model = model
        self._default_mode = _normalize_claude_mode(permission_mode)
        self._default_effort = effort
        self._default_thinking = dict(thinking) if thinking is not None else None
        self._system_prompt = system_prompt
        self._tools = tools
        self._allowed_tools = allowed_tools
        self._extra_env = dict(extra_env or {})
        self._sdk_options = dict(sdk_options or {})
        raw_mcp_norm: dict[str, dict[str, object]] = {}
        if mcp_servers:
            for k, v in mcp_servers.items():
                raw_mcp_norm[k] = dict(v)
        self._raw_mcp = raw_mcp_norm
        self._default_mcp = self._initial_acp_mcp(raw_mcp_norm)
        self._state_by_id: dict[str, _ClaudeSessionState] = {}
        self._capture_seen = 0

        self.capture_path = ""
        if capture:
            if isinstance(capture, (str, os.PathLike)):
                self.capture_path = str(Path(capture).resolve())
                os.makedirs(os.path.dirname(self.capture_path), exist_ok=True)
                open(self.capture_path, "w").close()
            elif os.path.isfile(WIRE_NODE_ADDON):
                os.makedirs(ws, exist_ok=True)
                fd, self.capture_path = tempfile.mkstemp(prefix="claude-acp-", suffix=".jsonl", dir=ws)
                os.close(fd)

        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._loop_lock = threading.Lock()

    @staticmethod
    def _initial_acp_mcp(raw: Mapping[str, Mapping[str, object]]) -> tuple[ACPMcpServer, ...]:
        from wirecap.runtime.mcp import AnyMCPServerSpec

        convertible: dict[str, AnyMCPServerSpec] = {}
        for name, spec in raw.items():
            if spec.get("type") == "sdk":
                continue
            convertible[name] = cast(AnyMCPServerSpec, dict(spec))
        return tuple(mcp_servers_to_acp(convertible)) if convertible else ()

    def _sdk(self) -> ACPSDK:
        return cast(ACPSDK, _client_mod._load_sdk())

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = threading.Event()
            created: list[asyncio.AbstractEventLoop] = []

            def _run_loop() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                created.append(loop)
                ready.set()
                loop.run_forever()
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
                loop.close()

            t = threading.Thread(target=_run_loop, name="claude-acp-loop", daemon=True)
            t.start()
            ready.wait(timeout=5.0)
            self._loop = created[0]
            self._loop_thread = t
            return self._loop

    def _build_config_options(self, st: _ClaudeSessionState) -> tuple[SessionConfigOption, ...]:
        model_val = st.model or "default"
        model_opts = [SessionConfigSelectOption("default", "Default")]
        if st.model and st.model != "default":
            model_opts.append(SessionConfigSelectOption(st.model, st.model))
        effort_val = st.effort or "medium"
        return (
            SessionConfigSelect(
                id="mode",
                name="Permission Mode",
                category="mode",
                current_value=st.mode,
                options=tuple(SessionConfigSelectOption(m.id, m.name, m.description) for m in _CLAUDE_MODES),
            ),
            SessionConfigSelect(
                id="model",
                name="Model",
                category="model",
                current_value=model_val,
                options=tuple(model_opts),
            ),
            SessionConfigSelect(
                id="thinking",
                name="Effort",
                category="thought_level",
                current_value=effort_val,
                options=_EFFORT_OPTIONS,
            ),
        )

    def _build_setup(self, st: _ClaudeSessionState) -> SessionSetupState:
        return SessionSetupState(
            session_id=st.session_id,
            modes=SessionModeState(current_mode_id=st.mode, available_modes=_CLAUDE_MODES),
            config_options=self._build_config_options(st),
        )

    def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse:
        _ = request
        if self._init_response is not None:
            return self._init_response
        sdk = self._sdk()
        sdk_ver = str(getattr(sdk, "__version__", "0.1.0"))
        caps = AgentCapabilities(
            load_session=True,
            prompt_capabilities=PromptCapabilities(image=True, audio=False, embedded_context=True),
            mcp_capabilities=McpCapabilities(http=True, sse=True),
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
        auth = (
            AuthMethod(
                id="anthropic-api-key",
                name="Anthropic API Key",
                type="env_var",
                vars=(AuthEnvVar(name="ANTHROPIC_API_KEY", secret=True),),
            ),
            AuthMethod(id="claude-ai", name="Claude Code Login", description="Authenticate via `claude login`"),
        )
        resp = InitializeResponse(
            protocol_version=1,
            agent_capabilities=caps,
            auth_methods=auth,
            agent_info=Implementation(name="claude-acp", version=sdk_ver, title="TaskSolver Claude ACP"),
        )
        self._init_response = resp
        return resp

    def authenticate(self, method_id: str, *, meta: JSONObject | None = None) -> JSONObject:
        if method_id == "anthropic-api-key":
            key = (meta or {}).get("apiKey") or self._api_key or os.environ.get("ANTHROPIC_API_KEY")
            if not isinstance(key, str) or not key:
                raise ACPError.auth_required("Provide ANTHROPIC_API_KEY")
            self._api_key = key
        return {}

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = meta
        sid = str(uuid.uuid4())
        merged_mcp = tuple(list(self._default_mcp) + list(mcp_servers))
        st = _ClaudeSessionState(
            session_id=sid,
            is_resumed=False,
            cwd=cwd,
            additional_directories=tuple(additional_directories),
            mcp_servers=merged_mcp,
            mode=self._default_mode,
            model=self._default_model,
            effort=self._default_effort,
            thinking=dict(self._default_thinking) if self._default_thinking is not None else None,
        )
        self._state_by_id[sid] = st
        return self._build_setup(st)

    def _resume_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = meta
        existing = self._state_by_id.get(session_id)
        if existing is not None:
            return self._build_setup(existing)
        merged_mcp = tuple(list(self._default_mcp) + list(mcp_servers or ()))
        st = _ClaudeSessionState(
            session_id=session_id,
            is_resumed=True,
            cwd=cwd,
            additional_directories=tuple(additional_directories),
            mcp_servers=merged_mcp,
            mode=self._default_mode,
            model=self._default_model,
            effort=self._default_effort,
            thinking=dict(self._default_thinking) if self._default_thinking is not None else None,
        )
        self._state_by_id[session_id] = st
        return self._build_setup(st)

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
        sdk = self._sdk()
        msgs = sdk.get_session_messages(session_id, directory=cwd)
        if not msgs:
            msgs = sdk.get_session_messages(session_id, directory=None)
        replayed: list[SessionUpdate] = []
        for entry in msgs:
            raw_msg = entry.message
            if not isinstance(raw_msg, dict):
                continue
            msg_map = cast(Mapping[str, object], raw_msg)
            content = msg_map.get("content")
            if entry.type == "user":
                if isinstance(content, str) and content:
                    upd: SessionUpdate = UserMessageChunk(content=TextContent(text=content), message_id=entry.uuid)
                    replayed.append(upd)
                    self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
                elif isinstance(content, list):
                    for blk in cast(Sequence[object], content):
                        if not isinstance(blk, dict):
                            continue
                        bmap = cast(Mapping[str, object], blk)
                        btype = bmap.get("type")
                        if btype == "text" and isinstance(bmap.get("text"), str):
                            upd = UserMessageChunk(content=TextContent(text=str(bmap["text"])), message_id=entry.uuid)
                            replayed.append(upd)
                            self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
                        elif btype == "tool_result" and isinstance(bmap.get("tool_use_id"), str):
                            t_out = bmap.get("content")
                            out_txt = t_out if isinstance(t_out, str) else ""
                            upd = ToolCallProgress(
                                tool_call_update=ToolCallUpdate(
                                    tool_call_id=str(bmap["tool_use_id"]),
                                    status="failed" if bmap.get("is_error") else "completed",
                                    content=(ToolCallBlockContent(content=TextContent(text=out_txt)),) if out_txt else None,
                                )
                            )
                            replayed.append(upd)
                            self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
            else:
                if isinstance(content, list):
                    for blk in cast(Sequence[object], content):
                        if not isinstance(blk, dict):
                            continue
                        bmap = cast(Mapping[str, object], blk)
                        btype = bmap.get("type")
                        if btype == "text" and isinstance(bmap.get("text"), str):
                            upd = AgentMessageChunk(content=TextContent(text=str(bmap["text"])), message_id=entry.uuid)
                            replayed.append(upd)
                            self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
                        elif btype == "thinking" and isinstance(bmap.get("thinking"), str):
                            upd = AgentThoughtChunk(content=TextContent(text=str(bmap["thinking"])), message_id=entry.uuid)
                            replayed.append(upd)
                            self._route_session_notification(SessionNotification(session_id=session_id, update=upd))
                        elif btype == "tool_use" and isinstance(bmap.get("id"), str) and isinstance(bmap.get("name"), str):
                            raw_in_obj = bmap.get("input")
                            tin = cast(JSONObject, _sanitize_json_val(cast(Mapping[object, object], raw_in_obj))) if isinstance(raw_in_obj, dict) else {}
                            tc = _claude_tool_to_call(str(bmap["id"]), str(bmap["name"]), tin, status="completed")
                            upd = ToolCallStart(tool_call=tc)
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
        _ = meta
        sdk = self._sdk()
        dir_str = self._abs_path(cwd) if cwd is not None else None
        offset = int(cursor) if cursor and cursor.isdigit() else 0
        limit = 50
        rows = sdk.list_sessions(directory=dir_str, limit=limit + 1, offset=offset)
        next_cursor = str(offset + limit) if len(rows) > limit else None
        sliced = rows[:limit]
        infos = tuple(
            SessionInfo(
                session_id=r.session_id,
                cwd=r.cwd or dir_str or self.workspace,
                title=r.summary,
                updated_at=datetime.fromtimestamp(r.last_modified / 1000.0, tz=timezone.utc).isoformat(),
            )
            for r in sliced
        )
        return ListSessionsResponse(sessions=infos, next_cursor=next_cursor)

    def _fork_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] | None = None,
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        sdk = self._sdk()
        try:
            forked = sdk.fork_session(session_id, directory=cwd)
        except FileNotFoundError:
            forked = sdk.fork_session(session_id, directory=None)
        return self._resume_session_raw(
            forked.session_id,
            cwd,
            additional_directories=additional_directories,
            mcp_servers=mcp_servers,
            meta=meta,
        )

    def _stop_session_actor(self, st: _ClaudeSessionState) -> None:
        q = st.cmd_queue
        task = st.actor_task
        if q is None or task is None or task.done():
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        done: ThreadFuture[None] = ThreadFuture()
        cmd = _ActorCommand(kind="stop", done=done)
        loop.call_soon_threadsafe(q.put_nowait, cmd)
        try:
            done.result(timeout=5.0)
        except Exception:
            pass

    def close_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self.cancel_session(session_id)
        st = self._state_by_id.pop(session_id, None)
        if st is not None:
            self._stop_session_actor(st)
        self._unregister_session(session_id)

    def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        cwd = st.cwd if st is not None else self.workspace
        self.close_session(session_id)
        sdk = self._sdk()
        try:
            sdk.delete_session(session_id, directory=cwd)
        except FileNotFoundError:
            sdk.delete_session(session_id, directory=None)

    def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        if st is None:
            raise ACPError.resource_not_found(f"session://{session_id}")
        norm = _normalize_claude_mode(mode_id)
        st.mode = norm
        if st.cmd_queue is not None and st.actor_task is not None and not st.actor_task.done() and self._loop is not None:
            done: ThreadFuture[None] = ThreadFuture()
            self._loop.call_soon_threadsafe(st.cmd_queue.put_nowait, _ActorCommand(kind="set_mode", done=done, arg=norm))
            done.result(timeout=self.timeout)
        self._route_session_notification(
            SessionNotification(session_id=session_id, update=CurrentModeUpdate(current_mode_id=norm))
        )
        self._route_session_notification(
            SessionNotification(
                session_id=session_id,
                update=ConfigOptionUpdate(config_options=self._build_config_options(st)),
            )
        )

    def set_session_model(self, session_id: str, model_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        if st is None:
            raise ACPError.resource_not_found(f"session://{session_id}")
        st.model = None if model_id == "default" else model_id
        if st.cmd_queue is not None and st.actor_task is not None and not st.actor_task.done() and self._loop is not None:
            done: ThreadFuture[None] = ThreadFuture()
            self._loop.call_soon_threadsafe(st.cmd_queue.put_nowait, _ActorCommand(kind="set_model", done=done, arg=model_id))
            done.result(timeout=self.timeout)
        self._route_session_notification(
            SessionNotification(
                session_id=session_id,
                update=ConfigOptionUpdate(config_options=self._build_config_options(st)),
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
        st = self._state_by_id.get(session_id)
        if st is None:
            raise ACPError.resource_not_found(f"session://{session_id}")
        val_str = str(value).lower() if isinstance(value, bool) else value
        if config_id == "mode":
            self.set_session_mode(session_id, val_str)
        elif config_id == "model":
            self.set_session_model(session_id, val_str)
        elif config_id in ("thinking", "effort", "thought_level"):
            st.effort = val_str
            # Effort is a startup CLI option; recycle any idle actor so the next turn applies it.
            sess = self._sessions.get(session_id)
            if sess is None or sess._active_stream is None:
                self._stop_session_actor(st)
            self._route_session_notification(
                SessionNotification(
                    session_id=session_id,
                    update=ConfigOptionUpdate(config_options=self._build_config_options(st)),
                )
            )
        else:
            raise ACPError.invalid_params(f"Unsupported Claude config option {config_id!r}")
        return self._build_config_options(st)

    def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        if st is None:
            return
        st.cancelled = True
        st.cancel_event.set()
        client = st.live_client
        loop = self._loop
        if client is not None and loop is not None and not loop.is_closed():
            try:
                _ = asyncio.run_coroutine_threadsafe(client.interrupt(), loop)
            except Exception:
                pass

    def _build_sdk_options(self, sdk: ACPSDK, st: _ClaudeSessionState) -> object:
        from wirecap.runtime.mcp import env_wrapped_any

        opts: dict[str, object] = dict(self._sdk_options)
        executable = bundled_cli()
        opts["cli_path"] = executable

        env: dict[str, str] = {name: "" for name in PARENT_SESSION_ENV if os.environ.get(name)}
        if self.capture_path and os.path.isfile(WIRE_NODE_ADDON):
            cap_env = linked_env(self.capture_path)
            cap_env.pop("WIRE_MP_BOOT_FD", None)
            env.update(cap_env)
        cfg_env = opts.get("env")
        if isinstance(cfg_env, Mapping):
            for k, v in cast(Mapping[object, object], cfg_env).items():
                if isinstance(k, str) and isinstance(v, str):
                    env[k] = v
        env.update(self._extra_env)
        if self._api_key is not None:
            env["ANTHROPIC_API_KEY"] = self._api_key

        opts["env"] = env
        opts["cwd"] = st.cwd
        opts["permission_mode"] = st.mode
        opts["include_partial_messages"] = True
        if st.additional_directories:
            opts["add_dirs"] = list(st.additional_directories)
        if st.model is not None:
            opts["model"] = st.model
        if st.effort is not None:
            opts["effort"] = st.effort
        if st.thinking is not None:
            opts["thinking"] = st.thinking
        if self._system_prompt is not None:
            opts["system_prompt"] = self._system_prompt
        opts["tools"] = _tool_names(self._tools)

        # Preserve in-process SDK MCP servers alongside ACP transport servers.
        servers: dict[str, Mapping[str, object]] = {}
        for name, raw_spec in self._raw_mcp.items():
            if raw_spec.get("type") == "sdk":
                servers[name] = dict(raw_spec)
        for name, spec in acp_to_mcp_servers(st.mcp_servers).items():
            servers[name] = cast(Mapping[str, object], env_wrapped_any(spec)) if os.name == "posix" else dict(spec)
        if servers or self._raw_mcp == {}:
            if servers or "strict_mcp_config" in opts:
                opts["mcp_servers"] = servers
                opts["strict_mcp_config"] = True

        if st.is_resumed:
            opts["resume"] = st.session_id
        else:
            opts["session_id"] = st.session_id

        if st.mode != "bypassPermissions" and not opts.get("permission_prompt_tool_name"):
            opts["allowed_tools"] = _tool_names(self._allowed_tools) or []
            if not opts["allowed_tools"]:
                async def _can_use_tool(
                    tool_name: str,
                    tool_input: Mapping[str, JSONValue],
                    ctx: SDKToolPermissionContext,
                ) -> object:
                    return await self._handle_can_use_tool(sdk, st, tool_name, tool_input, ctx)

                opts["can_use_tool"] = _can_use_tool
        else:
            opts["allowed_tools"] = _tool_names(self._allowed_tools) or []

        return sdk.ClaudeAgentOptions(**opts)

    async def _handle_can_use_tool(
        self,
        sdk: ACPSDK,
        st: _ClaudeSessionState,
        tool_name: str,
        tool_input: Mapping[str, JSONValue],
        ctx: SDKToolPermissionContext,
    ) -> object:
        if tool_name == "AskUserQuestion" and self.handlers.elicitation_handler is not None:
            handler = self.handlers.elicitation_handler
            questions = tool_input.get("questions")
            msg_txt = ctx.title or "Input requested"
            if isinstance(questions, list) and questions and isinstance(questions[0], dict):
                q0 = cast(Mapping[str, JSONValue], questions[0]).get("question")
                if isinstance(q0, str) and q0:
                    msg_txt = q0
            elic = ElicitationRequest(
                mode="form",
                message=msg_txt,
                session_id=st.session_id,
                tool_call_id=ctx.tool_use_id,
                requested_schema=dict(tool_input),
            )
            eresp = await asyncio.to_thread(handler, elic)
            if eresp.action == "accept":
                updated: JSONObject = {**dict(tool_input), "answers": eresp.content or {}}
                return sdk.PermissionResultAllow(updated_input=updated)
            return sdk.PermissionResultDeny(message="User declined question", interrupt=eresp.action == "cancel")

        call_id = ctx.tool_use_id or str(uuid.uuid4())
        tc = _claude_tool_to_call(call_id, tool_name, tool_input, status="pending")
        perm_req = RequestPermissionRequest(
            session_id=st.session_id,
            tool_call=ToolCallUpdate(
                tool_call_id=tc.tool_call_id,
                title=ctx.title or tc.title,
                kind=tc.kind,
                status="pending",
                locations=tuple(tc.locations) if tc.locations else None,
                raw_input=dict(tool_input),
            ),
            options=(
                PermissionOption("allow_once", "Allow once", "allow_once"),
                PermissionOption("allow_always", "Allow always", "allow_always"),
                PermissionOption("reject_once", "Reject", "reject_once"),
            ),
        )
        perm_resp = await asyncio.to_thread(
            resolve_permission, perm_req, self.handlers.permission_policy, cancelled=st.cancel_event
        )
        if isinstance(perm_resp.outcome, PermissionSelected) and perm_resp.outcome.option_id in ("allow_once", "allow_always"):
            return sdk.PermissionResultAllow(updated_input=dict(tool_input))
        return sdk.PermissionResultDeny(
            message="Tool call rejected by ACP client",
            interrupt=not isinstance(perm_resp.outcome, PermissionSelected),
        )

    def _ensure_actor(self, st: _ClaudeSessionState) -> asyncio.Queue[_ActorCommand]:
        loop = self._ensure_loop()
        if st.actor_task is not None and not st.actor_task.done() and st.cmd_queue is not None:
            return st.cmd_queue
        sdk = self._sdk()
        ready_fut: ThreadFuture[asyncio.Queue[_ActorCommand]] = ThreadFuture()

        async def _actor_main() -> None:
            q: asyncio.Queue[_ActorCommand] = asyncio.Queue()
            st.cmd_queue = q
            try:
                opts = self._build_sdk_options(sdk, st)
                async with sdk.ClaudeSDKClient(options=opts) as client:
                    st.live_client = client
                    st.is_resumed = True
                    ready_fut.set_result(q)
                    while True:
                        cmd = await q.get()
                        if cmd.kind == "stop":
                            cmd.done.set_result(None)
                            break
                        if cmd.kind == "set_mode":
                            try:
                                await client.set_permission_mode(cmd.arg or "default")
                                cmd.done.set_result(None)
                            except BaseException as exc:
                                cmd.done.set_exception(exc)
                        elif cmd.kind == "set_model":
                            try:
                                m = None if cmd.arg in (None, "default") else cmd.arg
                                await client.set_model(m)
                                cmd.done.set_result(None)
                            except BaseException as exc:
                                cmd.done.set_exception(exc)
                        elif cmd.kind == "prompt":
                            await self._execute_turn_on_actor(sdk, client, st, cmd)
                            cmd.done.set_result(None)
            except BaseException as exc:
                if not ready_fut.done():
                    ready_fut.set_exception(exc)
            finally:
                st.live_client = None
                st.actor_task = None

        def _spawn() -> None:
            st.actor_task = loop.create_task(_actor_main())

        loop.call_soon_threadsafe(_spawn)
        return ready_fut.result(timeout=self.timeout)

    @staticmethod
    def _blocks_to_claude_content(blocks: Sequence[ContentBlock]) -> str | list[JSONObject]:
        if len(blocks) == 1 and isinstance(blocks[0], TextContent):
            return blocks[0].text
        out: list[JSONObject] = []
        for b in blocks:
            if isinstance(b, TextContent):
                out.append({"type": "text", "text": b.text})
            elif isinstance(b, ImageContent):
                if b.data:
                    out.append({
                        "type": "image",
                        "source": {"type": "base64", "media_type": b.mime_type, "data": b.data},
                    })
                elif b.uri:
                    out.append({"type": "image", "source": {"type": "url", "url": b.uri}})
            else:
                out.append({"type": "text", "text": format_block_as_text(b)})
        return out or ""

    async def _execute_turn_on_actor(
        self,
        sdk: ACPSDK,
        client: ACPSDKClient,
        st: _ClaudeSessionState,
        cmd: _ActorCommand,
    ) -> None:
        session = cmd.session
        stream = cmd.stream
        acc = cmd.acc
        assert session is not None and stream is not None and acc is not None

        def _emit(upd: SessionUpdate) -> None:
            acc.feed(upd)
            self._route_session_notification(SessionNotification(session_id=st.session_id, update=upd))

        content_payload = self._blocks_to_claude_content(cmd.blocks)

        async def _stream_msg() -> AsyncIterator[JSONObject]:
            content_json: JSONValue = (
                content_payload
                if isinstance(content_payload, str)
                else [cast(JSONValue, item) for item in content_payload]
            )
            msg_body: JSONObject = {"role": "user", "content": content_json}
            yield {
                "type": "user",
                "message": msg_body,
                "parent_tool_use_id": None,
                "session_id": st.session_id,
            }

        timed_out = threading.Event()
        timer: threading.Timer | None = None
        if cmd.timeout > 0:
            def _on_timeout() -> None:
                timed_out.set()
                self.cancel_session(st.session_id)
            timer = threading.Timer(cmd.timeout, _on_timeout)
            timer.daemon = True
            timer.start()

        streamed_text = False
        streamed_thought = False
        last_text = ""
        detected_model = st.model
        sdk_usage: Usage | None = None
        total_cost: float | None = None
        stop_reason: StopReason = "end_turn"
        stream_cls = getattr(sdk, "StreamEvent", None)
        user_cls = getattr(sdk, "UserMessage", None)
        tool_use_cls = getattr(sdk, "ToolUseBlock", None)
        tool_res_cls = getattr(sdk, "ToolResultBlock", None)

        try:
            await client.query(content_payload if isinstance(content_payload, str) else _stream_msg())
            async for msg in client.receive_response():
                if isinstance(msg, sdk.SystemMessage) and msg.subtype == "init":
                    sid = msg.data.get("session_id")
                    if isinstance(sid, str) and sid:
                        st.is_resumed = True
                    cmds = msg.data.get("slash_commands")
                    if isinstance(cmds, list) and not st.commands_emitted:
                        avail = tuple(
                            AvailableCommand(name=str(c), description=f"Claude Code /{c}")
                            for c in cmds
                            if isinstance(c, str) and c
                        )
                        if avail:
                            st.commands_emitted = True
                            _emit(AvailableCommandsUpdate(available_commands=avail))

                elif stream_cls is not None and isinstance(msg, stream_cls):
                    ev_msg = cast("object", msg)
                    parent_id = getattr(ev_msg, "parent_tool_use_id", None)
                    if parent_id is not None:
                        continue
                    ev = cast(Mapping[str, JSONValue], getattr(ev_msg, "event", {}))
                    msg_uuid = str(getattr(ev_msg, "uuid", "") or "") or None
                    ev_type = ev.get("type")
                    if ev_type == "message_start":
                        streamed_text = False
                        streamed_thought = False
                    elif ev_type == "content_block_delta":
                        delta = ev.get("delta")
                        if isinstance(delta, dict):
                            dtype = delta.get("type")
                            if dtype == "text_delta" and isinstance(delta.get("text"), str) and delta["text"]:
                                streamed_text = True
                                _emit(AgentMessageChunk(content=TextContent(text=str(delta["text"])), message_id=msg_uuid))
                            elif dtype == "thinking_delta" and isinstance(delta.get("thinking"), str) and delta["thinking"]:
                                streamed_thought = True
                                _emit(AgentThoughtChunk(content=TextContent(text=str(delta["thinking"])), message_id=msg_uuid))

                elif isinstance(msg, sdk.AssistantMessage):
                    if msg.parent_tool_use_id is not None:
                        continue
                    detected_model = msg.model or detected_model
                    msg_texts: list[str] = []
                    for block in msg.content:
                        if isinstance(block, sdk.TextBlock):
                            msg_texts.append(block.text)
                            if not streamed_text and block.text:
                                _emit(AgentMessageChunk(content=TextContent(text=block.text)))
                        elif isinstance(block, sdk.ThinkingBlock):
                            if not streamed_thought and block.thinking:
                                _emit(AgentThoughtChunk(content=TextContent(text=block.thinking)))
                        elif tool_use_cls is not None and isinstance(block, tool_use_cls):
                            tid = str(getattr(block, "id", ""))
                            tname = str(getattr(block, "name", ""))
                            raw_in = cast(Mapping[str, JSONValue], _sanitize_json_val(getattr(block, "input", {})))
                            if tname == "TodoWrite":
                                entries = _todo_entries(raw_in)
                                if entries:
                                    _emit(PlanSnapshot(entries=entries))
                            tc = _claude_tool_to_call(tid, tname, raw_in, status="in_progress")
                            _emit(ToolCallStart(tool_call=tc))
                    if msg_texts:
                        last_text = "\n".join(msg_texts)
                    streamed_text = False
                    streamed_thought = False

                elif user_cls is not None and isinstance(msg, user_cls):
                    ucontent = getattr(msg, "content", None)
                    if isinstance(ucontent, list) and tool_res_cls is not None:
                        for block in cast(Sequence[object], ucontent):
                            if isinstance(block, tool_res_cls):
                                tid = str(getattr(block, "tool_use_id", ""))
                                rcontent = getattr(block, "content", None)
                                is_err = bool(getattr(block, "is_error", False))
                                txt_out = rcontent if isinstance(rcontent, str) else ""
                                _emit(
                                    ToolCallProgress(
                                        tool_call_update=ToolCallUpdate(
                                            tool_call_id=tid,
                                            status="failed" if is_err else "completed",
                                            content=(ToolCallBlockContent(content=TextContent(text=txt_out)),) if txt_out else None,
                                        )
                                    )
                                )

                elif isinstance(msg, sdk.ResultMessage):
                    total_cost = msg.total_cost_usd
                    u_dict = dict(msg.usage or {})

                    def _int_tok(key: str) -> int:
                        val = u_dict.get(key)
                        return val if isinstance(val, int) and not isinstance(val, bool) else 0

                    inp = _int_tok("input_tokens")
                    cread = _int_tok("cache_read_input_tokens")
                    ccreate = _int_tok("cache_creation_input_tokens")
                    out_tok = _int_tok("output_tokens")
                    tot_in = inp + cread + ccreate
                    sdk_usage = Usage(
                        input_tokens=tot_in,
                        cached_input_tokens=cread,
                        output_tokens=out_tok,
                        reasoning_output_tokens=0,
                        total_tokens=tot_in + out_tok,
                        raw=dict(u_dict),
                    )
                    ctx_win = max(sdk_usage.total_tokens, 200_000)
                    model_usage = getattr(msg, "model_usage", None)
                    if isinstance(model_usage, dict):
                        for mu in cast(Mapping[str, object], model_usage).values():
                            if isinstance(mu, dict):
                                cw = cast(Mapping[str, object], mu).get("contextWindow")
                                if isinstance(cw, int) and cw > 0:
                                    ctx_win = cw
                                    break
                    _emit(
                        UsageUpdate(
                            used=sdk_usage.total_tokens,
                            size=ctx_win,
                            cost=Cost(amount=total_cost, currency="USD") if total_cost is not None else None,
                        )
                    )

                    term_reason = getattr(msg, "terminal_reason", None)
                    raw_stop = getattr(msg, "stop_reason", None)
                    if st.cancelled or term_reason in ("aborted_streaming", "aborted_tools") or msg.subtype == "error_interrupted":
                        stop_reason = "cancelled"
                    elif msg.subtype == "error_max_turns" or term_reason == "max_turns":
                        stop_reason = "max_turn_requests"
                    elif raw_stop == "max_tokens":
                        stop_reason = "max_tokens"
                    elif raw_stop == "refusal":
                        stop_reason = "refusal"
                    else:
                        stop_reason = "end_turn"

                    if msg.result is not None:
                        last_text = msg.result
                    if timed_out.is_set() and not st.cancelled:
                        raise TimeoutError(f"Claude ACP turn timed out after {cmd.timeout}s")
                    if msg.is_error and stop_reason != "cancelled":
                        errs = getattr(msg, "errors", None)
                        detail = "; ".join(str(e) for e in cast(Sequence[object], errs)) if isinstance(errs, list) and errs else (last_text or msg.subtype)
                        raise ACPError(ErrorCode.INTERNAL_ERROR, f"Claude Agent SDK failed: {detail}")
                    break

            turns = self._slice_capture(last_text)
            acp_u = ACPUsage(
                input_tokens=sdk_usage.input_tokens,
                output_tokens=sdk_usage.output_tokens,
                total_tokens=sdk_usage.total_tokens,
                cached_read_tokens=sdk_usage.cached_input_tokens or None,
            ) if sdk_usage is not None else None
            resp = PromptResponse(stop_reason=stop_reason, usage=acp_u)
            res = acc.build(
                resp,
                model=detected_model,
                mode=st.mode,
                workspace=st.cwd,
                turns=turns,
                capture_path=self.capture_path,
                wire_usage=sdk_usage if not turns else None,
                fallback_text=last_text,
            )
            if total_cost is not None and res.total_cost_usd is None:
                res.total_cost_usd = total_cost
            stream.finish(resp, res)
        except BaseException as exc:
            stream.fail(exc)
        finally:
            if timer is not None:
                timer.cancel()
            with session._lock:
                if session._active_stream is stream:
                    session._active_stream = None

    def _slice_capture(self, expected_text: str) -> list[Event]:
        if not self.capture_path or not os.path.isfile(self.capture_path):
            return []
        until = time.monotonic() + 0.15
        while True:
            all_turns = load_capture_turns(self.capture_path, "claude_turn")
            turns = all_turns[self._capture_seen:]
            if (
                not expected_text
                or any(t.get("text") == expected_text for t in turns)
                or time.monotonic() >= until
            ):
                self._capture_seen = len(all_turns)
                return turns
            time.sleep(0.01)

    def start_prompt_stream(
        self,
        session: ACPSession,
        blocks: Sequence[ContentBlock],
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        _ = meta
        st = self._state_by_id.get(session.session_id)
        if st is None:
            st = _ClaudeSessionState(
                session_id=session.session_id,
                is_resumed=True,
                cwd=session.cwd,
                additional_directories=session.additional_directories,
                mcp_servers=self._default_mcp,
                mode=self._default_mode,
                model=self._default_model,
                effort=self._default_effort,
                thinking=dict(self._default_thinking) if self._default_thinking is not None else None,
            )
            self._state_by_id[session.session_id] = st
        st.cancelled = False
        st.cancel_event = threading.Event()

        acc = TurnAccumulator(session.session_id)
        stream = TurnStream(lambda: self.cancel_session(session.session_id))
        with session._lock:
            if session._active_stream is not None:
                raise RuntimeError(f"Session {session.session_id!r} already has an active prompt turn")
            session._active_stream = stream

        eff_timeout = self.timeout if timeout is None else timeout

        def _dispatch() -> None:
            try:
                q = self._ensure_actor(st)
                done: ThreadFuture[None] = ThreadFuture()
                cmd = _ActorCommand(
                    kind="prompt",
                    done=done,
                    session=session,
                    blocks=blocks,
                    stream=stream,
                    acc=acc,
                    timeout=eff_timeout,
                )
                assert self._loop is not None
                self._loop.call_soon_threadsafe(q.put_nowait, cmd)
            except BaseException as exc:
                with session._lock:
                    if session._active_stream is stream:
                        session._active_stream = None
                stream.fail(exc)

        threading.Thread(target=_dispatch, name=f"claude-acp-{session.session_id[:8]}", daemon=True).start()
        return stream

    def close(self) -> None:
        for sid in list(self._state_by_id):
            self.close_session(sid)
        super().close()
        with self._loop_lock:
            loop = self._loop
            thread = self._loop_thread
            self._loop = None
            self._loop_thread = None
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)


ACPClient = ClaudeACPDriver
