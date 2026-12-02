"""ACP v1 + superset driver adapting OpenAI Codex ``app-server`` + ``wirecap`` capture.

Maps every ACP v1 agent method, streaming ``session/update`` notification, and client
reverse-RPC (``session/request_permission`` and ``elicitation/create``) onto Codex's
JSON-RPC 2.0 ``app-server`` protocol while preserving TaskSolver's compiled-in ``wirecap``
capture and mid-turn ``turn/steer`` superset support.
"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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
    ConfigOptionUpdate,
    ContentBlock,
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
    PromptInput,
    PromptResponse,
    RequestPermissionRequest,
    ResourceLink,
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
    TurnAccumulator,
    TurnStream,
    UsageUpdate,
    UserMessageChunk,
    acp_to_mcp_servers,
    format_block_as_text,
    mcp_servers_to_acp,
    normalize_prompt_blocks,
    resolve_permission,
)
from wirecap.runtime.mcp import MCPServers, env_wrapped_any
from wirecap.runtime.workspace import ensure_git_workspace
from wirecap.types import Event, JSONObject, JSONValue

from ._env import CODEX_BIN, linked_env
from .client import _load_capture
from .config import mcp_flags
from .sdk import _stop_client
from .sessions import list_sessions as _list_rollout_sessions, read_transcript

_CODEX_MODES: Final[tuple[SessionMode, ...]] = (
    SessionMode("read-only", "Read Only", "Read-only sandbox with denied escalations."),
    SessionMode("default", "Workspace Write (Ask)", "Workspace-write sandbox requesting approval on escalation."),
    SessionMode("plan", "Plan", "Read-only planning mode."),
    SessionMode("auto", "Workspace Auto", "Workspace-write sandbox with automatic execution."),
    SessionMode("yolo", "Full Access", "Unrestricted sandbox with approvals bypassed."),
)

_EFFORT_OPTIONS: Final[tuple[SessionConfigSelectOption, ...]] = (
    SessionConfigSelectOption("none", "None"),
    SessionConfigSelectOption("minimal", "Minimal"),
    SessionConfigSelectOption("low", "Low"),
    SessionConfigSelectOption("medium", "Medium"),
    SessionConfigSelectOption("high", "High"),
    SessionConfigSelectOption("xhigh", "Extra High"),
)


def _mode_policies(mode_id: str) -> tuple[str, str]:
    """Map an ACP mode id to ``app-server`` ``(sandbox, approvalPolicy)`` wire strings."""
    if mode_id in ("read-only", "plan"):
        return "read-only", "never"
    if mode_id == "auto":
        return "workspace-write", "never"
    if mode_id == "yolo":
        return "danger-full-access", "never"
    return "workspace-write", "on-request"


@dataclass
class _CodexSessionState:
    session_id: str
    cwd: str
    mode: str
    model: str | None
    effort: str | None
    active_turn_id: str | None = None
    cancelled: bool = False


class CodexACPDriver(ACPBackendDriver):
    """ACP-superset driver backed by ``codex app-server`` + ``wirecap`` JSONL capture."""

    backend_name = "codex"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        timeout: float = 300.0,
        mcp_servers: MCPServers | None = None,
        codex_home: str | os.PathLike[str] | None = None,
        codex_bin: str | os.PathLike[str] | None = None,
        extra_env: Mapping[str, str] | None = None,
        config_overrides: Sequence[str] = (),
        capture: bool | str | os.PathLike[str] = True,
        system_prompt: str | None = None,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy = "allow_once",
        mode: str = "default",
        effort: str | None = None,
    ) -> None:
        ws = ensure_git_workspace(str(Path(workspace)) if workspace is not None else None)
        eff_handlers = handlers or ACPClientHandlers.local_defaults(
            workspace=ws,
            permission_policy=permission_policy,
        )
        super().__init__(handlers=eff_handlers, timeout=timeout)

        from openai_codex import Codex, CodexConfig
        from openai_codex.client import CodexClient

        self.workspace = ws
        self.codex_home = str(Path(codex_home).resolve()) if codex_home is not None else None
        self._default_model = model
        self._default_mode = mode
        self._default_effort = effort
        self._system_prompt = system_prompt
        self._default_mcp = mcp_servers_to_acp(mcp_servers)
        self._state_by_id: dict[str, _CodexSessionState] = {}
        self._turn_to_session: dict[str, str] = {}
        self._capture_seen = 0
        self._started = False
        self._start_lock = threading.Lock()

        self.capture_path = ""
        if capture:
            if isinstance(capture, (str, os.PathLike)):
                self.capture_path = str(Path(capture).resolve())
                os.makedirs(os.path.dirname(self.capture_path), exist_ok=True)
                open(self.capture_path, "w").close()
            else:
                fd, self.capture_path = tempfile.mkstemp(prefix="codex-acp-", suffix=".jsonl", dir=ws)
                os.close(fd)

        merged_extra = dict(extra_env or {})
        if api_key:
            merged_extra.setdefault("OPENAI_API_KEY", api_key)
        env = linked_env(self.capture_path or os.devnull, extra_env=merged_extra, codex_home=self.codex_home)
        env.pop("WIRE_MP_BOOT_FD", None)
        if not capture:
            env["WIRE_ENABLE"] = "0"

        flags = mcp_flags(mcp_servers) if mcp_servers else []
        for ovr in config_overrides:
            flags.extend(["--config", ovr])
        self._api_key = (env.get("OPENAI_API_KEY") or "").strip() or None
        if self._api_key:
            flags.extend(["--config", 'cli_auth_credentials_store="ephemeral"'])

        binary = str(Path(codex_bin or CODEX_BIN).resolve())
        if not os.path.isfile(binary):
            raise FileNotFoundError(f"Codex binary not found: {binary}; run pixi install")

        cfg = CodexConfig(
            codex_bin=binary,
            cwd=ws,
            env=env,
            launch_args_override=(
                sys.executable, "-m", "pycodex.sdk_process",
                binary, *flags, "app-server", "--listen", "stdio://",
            ),
            client_name="tasksolver-acp",
            client_title="TaskSolver Codex ACP",
            client_version="0.173.0",
        )
        sdk_wrapper = Codex.__new__(Codex)
        sdk_wrapper._client = CodexClient(config=cfg, approval_handler=self._handle_app_server_request)
        self._codex = sdk_wrapper
        self._rpc = sdk_wrapper._client

    def _ensure_started(self) -> str:
        with self._start_lock:
            if self._started:
                return self._rpc._runtime_version or "0.173.0"
            from openai_codex._initialize_metadata import validate_initialize_metadata

            self._rpc.start()
            self._codex._init = validate_initialize_metadata(self._rpc.initialize())
            if self._api_key:
                self._codex.login_api_key(self._api_key)
            self._started = True
            return self._rpc._runtime_version or "0.173.0"

    def _handle_app_server_request(self, method: str, params: dict[str, JSONValue] | None) -> dict[str, JSONValue]:
        payload: JSONObject = dict(params) if isinstance(params, dict) else {}
        thread_id = str(payload.get("threadId") or "")
        turn_id = str(payload.get("turnId") or "")
        session_id = thread_id or self._turn_to_session.get(turn_id, "")

        if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval"):
            item_id = str(payload.get("itemId") or turn_id or "approval")
            reason = str(payload.get("reason") or payload.get("command") or method)
            kind = "execute" if "commandExecution" in method else ("edit" if "fileChange" in method else "other")
            perm_req = RequestPermissionRequest(
                session_id=session_id,
                tool_call=ToolCallUpdate(
                    tool_call_id=item_id,
                    title=reason,
                    kind=kind,
                    status="pending",
                    raw_input=payload,
                ),
                options=(
                    PermissionOption("accept", "Allow once", "allow_once"),
                    PermissionOption("acceptForSession", "Allow for session", "allow_always"),
                    PermissionOption("decline", "Reject", "reject_once"),
                ),
            )
            st = self._state_by_id.get(session_id)
            cancel_ev = threading.Event()
            if st is not None and st.cancelled:
                cancel_ev.set()
            perm_resp = resolve_permission(perm_req, self.handlers.permission_policy, cancelled=cancel_ev)
            if isinstance(perm_resp.outcome, PermissionSelected):
                return {"decision": perm_resp.outcome.option_id}
            return {"decision": "cancel"}

        if method in ("item/tool/requestUserInput", "mcpServer/elicitation/request"):
            if self.handlers.elicitation_handler is not None:
                elic = ElicitationRequest(
                    mode="form",
                    message=str(payload.get("message") or "Input requested"),
                    session_id=session_id or None,
                    requested_schema=payload,
                )
                eresp = self.handlers.elicitation_handler(elic)
                if eresp.action == "accept":
                    return {"answers": eresp.content or {}}
            return {"answers": {}}

        return {}

    def _build_config_options(self, state: _CodexSessionState) -> tuple[SessionConfigOption, ...]:
        model_val = state.model or "default"
        model_opts = [SessionConfigSelectOption("default", "Default")]
        if state.model and state.model != "default":
            model_opts.append(SessionConfigSelectOption(state.model, state.model))
        effort_val = state.effort or "medium"
        return (
            SessionConfigSelect(
                id="mode",
                name="Mode",
                category="mode",
                current_value=state.mode,
                options=tuple(SessionConfigSelectOption(m.id, m.name, m.description) for m in _CODEX_MODES),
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
                name="Reasoning Effort",
                category="thought_level",
                current_value=effort_val,
                options=_EFFORT_OPTIONS,
            ),
        )

    def _build_setup(self, state: _CodexSessionState) -> SessionSetupState:
        return SessionSetupState(
            session_id=state.session_id,
            modes=SessionModeState(current_mode_id=state.mode, available_modes=_CODEX_MODES),
            config_options=self._build_config_options(state),
        )

    def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse:
        _ = request
        if self._init_response is not None:
            return self._init_response
        version = self._ensure_started()
        caps = AgentCapabilities(
            load_session=True,
            prompt_capabilities=PromptCapabilities(image=True, audio=False, embedded_context=True),
            mcp_capabilities=McpCapabilities(http=True, sse=False),
            session_capabilities=SessionCapabilities(
                list=True,
                resume=True,
                close=True,
                delete=True,
                fork=True,
                additional_directories=True,
            ),
            logout=True,
        )
        auth = (
            AuthMethod(
                id="openai-api-key",
                name="OpenAI API Key",
                type="env_var",
                vars=(AuthEnvVar(name="OPENAI_API_KEY", secret=True),),
            ),
            AuthMethod(id="chatgpt", name="ChatGPT Login", description="Authenticate via Codex account login"),
        )
        resp = InitializeResponse(
            protocol_version=1,
            agent_capabilities=caps,
            auth_methods=auth,
            agent_info=Implementation(name="codex-acp", version=version, title="TaskSolver Codex ACP"),
        )
        self._init_response = resp
        return resp

    def authenticate(self, method_id: str, *, meta: JSONObject | None = None) -> JSONObject:
        _ = self._ensure_started()
        if method_id == "openai-api-key":
            key = (meta or {}).get("apiKey") or self._api_key or os.environ.get("OPENAI_API_KEY")
            if not isinstance(key, str) or not key:
                raise ACPError.auth_required("Provide OPENAI_API_KEY")
            self._codex.login_api_key(key)
            return {}
        _ = self._rpc.account_login_start({"type": "chatgpt"})
        return {}

    def logout(self, *, meta: JSONObject | None = None) -> JSONObject:
        _ = meta
        _ = self._ensure_started()
        _ = self._rpc.account_logout()
        return {}

    def _mcp_config_dict(self, mcp_servers: Sequence[ACPMcpServer]) -> JSONObject:
        merged = list(self._default_mcp) + list(mcp_servers)
        if not merged:
            return {}
        raw_map = acp_to_mcp_servers(merged)
        cfg: JSONObject = {}
        for name, spec in raw_map.items():
            norm = cast(Mapping[str, object], env_wrapped_any(spec))
            if norm.get("type") in ("http", "sse"):
                entry: JSONObject = {"url": str(norm["url"])}
                headers = norm.get("headers")
                if isinstance(headers, Mapping) and headers:
                    hdr_map = cast(Mapping[str, object], headers)
                    entry["http_headers"] = {k: str(v) for k, v in hdr_map.items()}
                cfg[name] = entry
            else:
                cfg[name] = {
                    "command": str(norm["command"]),
                    "args": [str(a) for a in cast(list[str], norm["args"])],
                    "env": {str(k): str(v) for k, v in cast(Mapping[str, str], norm["env"]).items()},
                }
        return {"mcp_servers": cfg}

    def _thread_params(
        self,
        cwd: str,
        mode: str,
        mcp_servers: Sequence[ACPMcpServer] | None,
    ) -> JSONObject:
        sandbox, approval = _mode_policies(mode)
        params: JSONObject = {
            "cwd": cwd,
            "sandbox": sandbox,
            "approvalPolicy": approval,
        }
        if self._default_model:
            params["model"] = self._default_model
        if self._system_prompt:
            params["developerInstructions"] = self._system_prompt
        if mcp_servers is not None:
            mcp_cfg = self._mcp_config_dict(mcp_servers)
            if mcp_cfg:
                params["config"] = mcp_cfg
        return params

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = (additional_directories, meta)
        _ = self._ensure_started()
        ws = ensure_git_workspace(cwd)
        started = self._rpc.thread_start(self._thread_params(ws, self._default_mode, mcp_servers))
        tid = started.thread.id
        st = _CodexSessionState(
            session_id=tid,
            cwd=ws,
            mode=self._default_mode,
            model=self._default_model,
            effort=self._default_effort,
        )
        self._state_by_id[tid] = st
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
        _ = (additional_directories, meta)
        _ = self._ensure_started()
        ws = ensure_git_workspace(cwd)
        resumed = self._rpc.thread_resume(session_id, self._thread_params(ws, self._default_mode, mcp_servers))
        tid = resumed.thread.id
        st = _CodexSessionState(
            session_id=tid,
            cwd=ws,
            mode=self._default_mode,
            model=self._default_model,
            effort=self._default_effort,
        )
        self._state_by_id[tid] = st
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
        replayed: list[SessionUpdate] = []
        for row in read_transcript(session_id, home=self.codex_home):
            role = row.get("role")
            text = row.get("content")
            if not text:
                continue
            if role == "user":
                upd: SessionUpdate = UserMessageChunk(content=TextContent(text=text))
            else:
                upd = AgentMessageChunk(content=TextContent(text=text))
            replayed.append(upd)
            self._route_session_notification(SessionNotification(session_id=setup.session_id, update=upd))
        return setup, replayed

    def list_sessions(
        self,
        *,
        cwd: str | os.PathLike[str] | None = None,
        cursor: str | None = None,
        meta: JSONObject | None = None,
    ) -> ListSessionsResponse:
        _ = meta
        _ = self._ensure_started()
        abs_cwd = self._abs_path(cwd) if cwd is not None else None
        params: JSONObject = {}
        if cursor is not None:
            params["cursor"] = cursor
        if abs_cwd is not None:
            params["cwd"] = abs_cwd
        try:
            res = self._rpc.thread_list(params)
            infos: list[SessionInfo] = []
            for item in res.data:
                updated_iso = datetime.fromtimestamp(item.updated_at, tz=timezone.utc).isoformat()
                infos.append(
                    SessionInfo(
                        session_id=item.id,
                        cwd=str(item.cwd),
                        title=item.name or item.preview,
                        updated_at=updated_iso,
                    )
                )
            return ListSessionsResponse(sessions=tuple(infos), next_cursor=res.next_cursor)
        except Exception:
            rows = _list_rollout_sessions(home=self.codex_home, cwd=abs_cwd)
            return ListSessionsResponse(
                sessions=tuple(
                    SessionInfo(session_id=str(r["session_id"]), cwd=str(r.get("cwd") or ""))
                    for r in rows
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
        _ = (additional_directories, meta)
        _ = self._ensure_started()
        ws = ensure_git_workspace(cwd)
        forked = self._rpc.thread_fork(session_id, self._thread_params(ws, self._default_mode, mcp_servers))
        tid = forked.thread.id
        st = _CodexSessionState(
            session_id=tid,
            cwd=ws,
            mode=self._default_mode,
            model=self._default_model,
            effort=self._default_effort,
        )
        self._state_by_id[tid] = st
        return self._build_setup(st)

    def close_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        self.cancel_session(session_id)
        self._unregister_session(session_id)
        _ = self._state_by_id.pop(session_id, None)

    def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        _ = self._ensure_started()
        self.close_session(session_id)
        _ = self._rpc.thread_archive(session_id)

    def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        if st is None:
            raise ACPError.resource_not_found(f"session://{session_id}")
        st.mode = mode_id
        self._route_session_notification(
            SessionNotification(session_id=session_id, update=CurrentModeUpdate(current_mode_id=mode_id))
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
            self._route_session_notification(
                SessionNotification(
                    session_id=session_id,
                    update=ConfigOptionUpdate(config_options=self._build_config_options(st)),
                )
            )
        else:
            raise ACPError.invalid_params(f"Unsupported Codex config option {config_id!r}")
        return self._build_config_options(st)

    def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
        _ = meta
        st = self._state_by_id.get(session_id)
        if st is None:
            return
        st.cancelled = True
        tid = st.active_turn_id
        if tid:
            try:
                _ = self._rpc.turn_interrupt(session_id, tid)
            except Exception:
                pass

    def steer_session(self, session_id: str, prompt: PromptInput) -> None:
        st = self._state_by_id.get(session_id)
        if st is None or not st.active_turn_id:
            raise ACPError(ErrorCode.INVALID_PARAMS, f"Session {session_id!r} has no active turn to steer")
        items = self._blocks_to_codex_inputs(normalize_prompt_blocks(prompt))
        _ = self._rpc.turn_steer(session_id, st.active_turn_id, items)

    @staticmethod
    def _blocks_to_codex_inputs(blocks: Sequence[ContentBlock]) -> list[JSONObject]:
        inputs: list[JSONObject] = []
        for b in blocks:
            if isinstance(b, TextContent):
                inputs.append({"type": "text", "text": b.text})
            elif isinstance(b, ImageContent):
                inputs.append({"type": "image", "url": b.to_data_url()})
            elif isinstance(b, ResourceLink):
                fp = b.file_path()
                if fp and b.mime_type and b.mime_type.startswith("image/"):
                    inputs.append({"type": "localImage", "path": fp})
                else:
                    inputs.append({"type": "text", "text": format_block_as_text(b)})
            else:
                inputs.append({"type": "text", "text": format_block_as_text(b)})
        return inputs or [{"type": "text", "text": ""}]

    def start_prompt_stream(
        self,
        session: ACPSession,
        blocks: Sequence[ContentBlock],
        *,
        timeout: float | None = None,
        meta: JSONObject | None = None,
    ) -> TurnStream:
        _ = meta
        _ = self._ensure_started()
        st = self._state_by_id.get(session.session_id)
        if st is None:
            st = _CodexSessionState(
                session_id=session.session_id,
                cwd=session.cwd,
                mode=self._default_mode,
                model=self._default_model,
                effort=self._default_effort,
            )
            self._state_by_id[session.session_id] = st
        st.cancelled = False

        acc = TurnAccumulator(session.session_id)
        stream = TurnStream(lambda: self.cancel_session(session.session_id))
        with session._lock:
            if session._active_stream is not None:
                raise RuntimeError(f"Session {session.session_id!r} already has an active prompt turn")
            session._active_stream = stream

        sandbox, approval = _mode_policies(st.mode)
        turn_params: JSONObject = {
            "cwd": st.cwd,
            "approvalPolicy": approval,
            "sandboxPolicy": (
                {"type": "readOnly"} if sandbox == "read-only"
                else ({"type": "dangerFullAccess"} if sandbox == "danger-full-access"
                      else {"type": "workspaceWrite", "writableRoots": [st.cwd, *session.additional_directories], "networkAccess": True})
            ),
        }
        if st.model:
            turn_params["model"] = st.model
        if st.effort:
            turn_params["effort"] = st.effort

        input_items = self._blocks_to_codex_inputs(blocks)
        eff_timeout = self.timeout if timeout is None else timeout

        def _emit(upd: SessionUpdate) -> None:
            acc.feed(upd)
            self._route_session_notification(SessionNotification(session_id=session.session_id, update=upd))

        def _worker() -> None:
            from openai_codex.generated.v2_all import (
                AgentMessageDeltaNotification,
                AgentMessageThreadItem,
                CommandExecutionOutputDeltaNotification,
                ItemCompletedNotification,
                ItemStartedNotification,
                ReasoningSummaryTextDeltaNotification,
                ReasoningTextDeltaNotification,
                ThreadTokenUsageUpdatedNotification,
                TurnCompletedNotification,
                TurnPlanUpdatedNotification,
            )

            turn_id = ""
            timer: threading.Timer | None = None
            timed_out = threading.Event()
            cmd_buffers: dict[str, list[str]] = {}
            sdk_usage: Usage | None = None
            final_text_fallback = ""
            try:
                started = self._rpc.turn_start(session.session_id, input_items, params=turn_params)
                turn_id = started.turn.id
                st.active_turn_id = turn_id
                self._turn_to_session[turn_id] = session.session_id
                self._rpc.register_turn_notifications(turn_id)

                if st.cancelled:
                    _ = self._rpc.turn_interrupt(session.session_id, turn_id)

                if eff_timeout > 0:
                    def _on_timeout() -> None:
                        timed_out.set()
                        self.cancel_session(session.session_id)
                    timer = threading.Timer(eff_timeout, _on_timeout)
                    timer.daemon = True
                    timer.start()

                stop_reason: StopReason = "end_turn"
                while True:
                    notif = self._rpc.next_turn_notification(turn_id)
                    p = notif.payload
                    if notif.method == "item/agentMessage/delta" and isinstance(p, AgentMessageDeltaNotification):
                        if p.delta:
                            _emit(AgentMessageChunk(content=TextContent(text=p.delta), message_id=p.item_id))
                    elif notif.method == "item/reasoning/textDelta" and isinstance(p, ReasoningTextDeltaNotification):
                        if p.delta:
                            _emit(AgentThoughtChunk(content=TextContent(text=p.delta), message_id=p.item_id))
                    elif notif.method == "item/reasoning/summaryTextDelta" and isinstance(p, ReasoningSummaryTextDeltaNotification):
                        if p.delta:
                            _emit(AgentThoughtChunk(content=TextContent(text=p.delta), message_id=p.item_id))
                    elif notif.method == "item/started" and isinstance(p, ItemStartedNotification):
                        tc = _thread_item_to_tool_call(p.item.root, status="in_progress")
                        if tc is not None:
                            _emit(ToolCallStart(tool_call=tc))
                    elif notif.method == "item/commandExecution/outputDelta" and isinstance(p, CommandExecutionOutputDeltaNotification):
                        buf = cmd_buffers.setdefault(p.item_id, [])
                        buf.append(p.delta)
                        _emit(ToolCallProgress(tool_call_update=ToolCallUpdate(
                            tool_call_id=p.item_id,
                            status="in_progress",
                            content=(ToolCallBlockContent(content=TextContent(text="".join(buf))),),
                        )))
                    elif notif.method == "item/completed" and isinstance(p, ItemCompletedNotification):
                        root_item = p.item.root
                        if isinstance(root_item, AgentMessageThreadItem) and root_item.text:
                            final_text_fallback = root_item.text
                        tcu = _thread_item_to_tool_update(root_item)
                        if tcu is not None:
                            _emit(ToolCallProgress(tool_call_update=tcu))
                    elif notif.method == "turn/plan/updated" and isinstance(p, TurnPlanUpdatedNotification):
                        entries: list[PlanEntry] = []
                        for step in p.plan:
                            st_val = step.status.value
                            mapped_st: Literal["pending", "in_progress", "completed"] = (
                                "completed" if st_val == "completed"
                                else ("in_progress" if st_val in ("inProgress", "in_progress") else "pending")
                            )
                            entries.append(PlanEntry(content=step.step, status=mapped_st))
                        _emit(PlanSnapshot(entries=tuple(entries)))
                    elif notif.method == "thread/tokenUsage/updated" and isinstance(p, ThreadTokenUsageUpdatedNotification):
                        tu = p.token_usage
                        last = tu.last
                        sdk_usage = Usage(
                            input_tokens=last.input_tokens,
                            cached_input_tokens=last.cached_input_tokens,
                            output_tokens=last.output_tokens,
                            reasoning_output_tokens=last.reasoning_output_tokens,
                            total_tokens=last.total_tokens,
                            raw=cast(dict[str, object], last.model_dump(by_alias=True, mode="json")),
                        )
                        ctx_win = tu.model_context_window or max(tu.total.total_tokens, 1)
                        _emit(UsageUpdate(used=tu.total.total_tokens, size=ctx_win))
                    elif notif.method == "turn/completed" and isinstance(p, TurnCompletedNotification) and p.turn.id == turn_id:
                        status_str = p.turn.status.value
                        if status_str == "interrupted" or st.cancelled:
                            stop_reason = "cancelled"
                        break

                if timed_out.is_set() and not st.cancelled:
                    raise TimeoutError(f"Codex ACP turn timed out after {eff_timeout}s")

                turns = self._slice_capture(final_text_fallback)
                acp_u = ACPUsage.from_wirecap_usage(sdk_usage) if sdk_usage else None
                resp = PromptResponse(stop_reason=stop_reason, usage=acp_u)
                res = acc.build(
                    resp,
                    model=st.model,
                    mode=st.mode,
                    workspace=st.cwd,
                    turns=turns,
                    capture_path=self.capture_path,
                    wire_usage=sdk_usage if not turns else None,
                    fallback_text=final_text_fallback,
                )
                stream.finish(resp, res)
            except BaseException as exc:
                stream.fail(exc)
            finally:
                if timer is not None:
                    timer.cancel()
                if turn_id:
                    self._rpc.unregister_turn_notifications(turn_id)
                    _ = self._turn_to_session.pop(turn_id, None)
                st.active_turn_id = None
                with session._lock:
                    if session._active_stream is stream:
                        session._active_stream = None

        threading.Thread(target=_worker, name=f"codex-acp-{session.session_id[:8]}", daemon=True).start()
        return stream

    def _slice_capture(self, expected_text: str) -> list[Event]:
        if not self.capture_path:
            return []
        until = time.monotonic() + 0.20
        while True:
            captured = _load_capture(self.capture_path)
            turns = captured[self._capture_seen:]
            if (
                not expected_text
                or any(t.get("text") == expected_text for t in turns)
                or time.monotonic() >= until
            ):
                self._capture_seen = len(captured)
                return turns
            time.sleep(0.01)

    def close(self) -> None:
        super().close()
        _ = _stop_client(self._codex)


def _sanitize_json(value: object) -> JSONValue:
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, Mapping):
        mapped = cast(Mapping[object, object], value)
        return {str(k): _sanitize_json(v) for k, v in mapped.items()}
    if isinstance(value, (list, tuple)):
        seq = cast(Sequence[object], value)
        return [_sanitize_json(v) for v in seq]
    return str(value)


def _thread_item_to_tool_call(item: object, *, status: Literal["in_progress", "completed", "failed"]) -> ToolCall | None:
    from openai_codex.generated.v2_all import (
        CommandExecutionThreadItem,
        FileChangeThreadItem,
        McpToolCallThreadItem,
        WebSearchThreadItem,
    )

    if isinstance(item, CommandExecutionThreadItem):
        cwd_str = str(item.cwd)
        locs = [ToolCallLocation(path=cwd_str)] if cwd_str else []
        return ToolCall(
            tool_call_id=item.id,
            title=item.command or "command",
            name="commandExecution",
            kind="execute",
            status=status,
            locations=locs,
            raw_input={"command": item.command, "cwd": cwd_str},
        )
    if isinstance(item, FileChangeThreadItem):
        locs = [ToolCallLocation(path=ch.path) for ch in item.changes]
        diffs = [ToolCallDiff(path=ch.path, new_text=ch.diff) for ch in item.changes]
        return ToolCall(
            tool_call_id=item.id,
            title="Edit files",
            name="fileChange",
            kind="edit",
            status=status,
            content=list(diffs),
            locations=locs,
            raw_input={"changes": [{"path": ch.path, "diff": ch.diff} for ch in item.changes]},
        )
    if isinstance(item, McpToolCallThreadItem):
        raw_args = _sanitize_json(cast(object, getattr(item, "arguments", None)))
        return ToolCall(
            tool_call_id=item.id,
            title=f"{item.server}.{item.tool}",
            name=item.tool,
            kind="other",
            status=status,
            raw_input=raw_args,
        )
    if isinstance(item, WebSearchThreadItem):
        return ToolCall(
            tool_call_id=item.id,
            title=item.query or "webSearch",
            name="webSearch",
            kind="fetch",
            status=status,
            raw_input={"query": item.query},
        )
    return None


def _thread_item_to_tool_update(item: object) -> ToolCallUpdate | None:
    from openai_codex.generated.v2_all import (
        CommandExecutionThreadItem,
        FileChangeThreadItem,
        McpToolCallThreadItem,
        WebSearchThreadItem,
    )

    if isinstance(item, CommandExecutionThreadItem):
        st_raw = item.status.value
        status: Literal["completed", "failed"] = "failed" if st_raw in ("failed", "declined") else "completed"
        out = item.aggregated_output or ""
        content = (ToolCallBlockContent(content=TextContent(text=out)),) if out else None
        return ToolCallUpdate(
            tool_call_id=item.id,
            status=status,
            content=content,
            raw_output={"exitCode": item.exit_code, "output": out},
        )
    if isinstance(item, FileChangeThreadItem):
        st_raw = item.status.value
        status = "failed" if st_raw in ("failed", "declined") else "completed"
        diffs = tuple(ToolCallDiff(path=ch.path, new_text=ch.diff) for ch in item.changes)
        return ToolCallUpdate(
            tool_call_id=item.id,
            status=status,
            content=diffs if diffs else None,
            raw_output={"status": st_raw},
        )
    if isinstance(item, McpToolCallThreadItem):
        st_raw = item.status.value
        status = "failed" if st_raw in ("failed", "declined") else "completed"
        err_msg = item.error.message if item.error is not None else None
        return ToolCallUpdate(
            tool_call_id=item.id,
            status=status,
            raw_output={"error": err_msg} if err_msg else {"status": st_raw},
        )
    if isinstance(item, WebSearchThreadItem):
        return ToolCallUpdate(
            tool_call_id=item.id,
            status="completed",
            raw_output={"query": item.query},
        )
    return None


ACPClient = CodexACPDriver
