"""Wire-compliant ACP v1 JSON-RPC 2.0 Agent Server wrapping any :class:`ACPBackendDriver`.

Turns *any* TaskSolver backend (``claude``, ``codex``, ``agy``, ``kimi``, or a direct VLM/API
model) into a standard ACP v1 NDJSON server over ``(stdin, stdout)`` or arbitrary text streams,
while forwarding ``session/update`` notifications and reverse-RPC requests
(``session/request_permission``, ``elicitation/create``, ``fs/*``, ``terminal/*``) to the
connected ACP client (e.g. Zed, JetBrains, Neovim, or another ``SubprocessACPDriver``) and
exposing TaskSolver superset extension methods (``_tasksolver/status``, ``_tasksolver/steer``,
``_tasksolver/system_message``, ``_tasksolver/turn_telemetry``).
"""

from __future__ import annotations

import queue
import sys
import threading
from collections.abc import Callable, Sequence
from typing import Final

from ...types import JSONObject, JSONValue
from .driver import ACPBackendDriver, ACPSession, ACPTurnResult
from .host import ACPClientHandlers, ElicitationRequest, ElicitationResponse
from .jsonrpc import JSONRPCPeer, LineReader, LineWriter, RequestId
from .schema import (
    ACPError,
    ACPUsage,
    ClientCapabilities,
    EnvVariable,
    InitializeRequest,
    PromptResponse,
    RequestPermissionRequest,
    RequestPermissionResponse,
    SessionNotification,
    TerminalExitStatus,
    TerminalOutputResponse,
    content_block_from_wire,
    mcp_server_from_wire,
)


class _RemoteFSProxy:
    def __init__(self, peer: JSONRPCPeer, *, allow_write: bool) -> None:
        self._peer = peer
        self.allow_write = allow_write

    def read_text_file(
        self, session_id: str, path: str, *, line: int | None = None, limit: int | None = None
    ) -> str:
        params: JSONObject = {"sessionId": session_id, "path": path}
        if line is not None:
            params["line"] = line
        if limit is not None:
            params["limit"] = limit
        res = self._peer.request("fs/read_text_file", params)
        if isinstance(res, dict) and isinstance(res.get("content"), str):
            return str(res["content"])
        return ""

    def write_text_file(self, session_id: str, path: str, content: str) -> None:
        if not self.allow_write:
            raise ACPError.method_not_found("fs/write_text_file")
        _ = self._peer.request(
            "fs/write_text_file", {"sessionId": session_id, "path": path, "content": content}
        )


class _RemoteTerminalProxy:
    def __init__(self, peer: JSONRPCPeer) -> None:
        self._peer = peer

    def create(
        self,
        session_id: str,
        command: str,
        *,
        args: Sequence[str] = (),
        env: Sequence[EnvVariable] = (),
        cwd: str | None = None,
        output_byte_limit: int | None = None,
    ) -> str:
        params: JSONObject = {
            "sessionId": session_id,
            "command": command,
            "args": list(args),
            "env": [e.to_wire() for e in env],
        }
        if cwd is not None:
            params["cwd"] = cwd
        if output_byte_limit is not None:
            params["outputByteLimit"] = output_byte_limit
        res = self._peer.request("terminal/create", params)
        if isinstance(res, dict) and isinstance(res.get("terminalId"), str):
            return str(res["terminalId"])
        raise ACPError(-32603, "Client terminal/create returned no terminalId")

    def output(self, session_id: str, terminal_id: str) -> TerminalOutputResponse:
        res = self._peer.request("terminal/output", {"sessionId": session_id, "terminalId": terminal_id})
        return TerminalOutputResponse.from_wire(res if isinstance(res, dict) else {})

    def wait_for_exit(self, session_id: str, terminal_id: str) -> TerminalExitStatus:
        res = self._peer.request(
            "terminal/wait_for_exit", {"sessionId": session_id, "terminalId": terminal_id}
        )
        return TerminalExitStatus.from_wire(res if isinstance(res, dict) else None) or TerminalExitStatus()

    def kill(self, session_id: str, terminal_id: str) -> None:
        _ = self._peer.request("terminal/kill", {"sessionId": session_id, "terminalId": terminal_id})

    def release(self, session_id: str, terminal_id: str) -> None:
        _ = self._peer.request("terminal/release", {"sessionId": session_id, "terminalId": terminal_id})

    def close_all(self) -> None:
        pass


class ACPServer:
    """Serves any :class:`ACPBackendDriver` over bidirectional ACP v1 NDJSON JSON-RPC 2.0."""

    def __init__(
        self,
        driver_factory: ACPBackendDriver | Callable[[ACPClientHandlers], ACPBackendDriver],
        *,
        reader: LineReader | None = None,
        writer: LineWriter | None = None,
    ) -> None:
        self._reader: Final = reader if reader is not None else sys.stdin
        self._writer: Final = writer if writer is not None else sys.stdout
        self._peer = JSONRPCPeer(
            self._reader,
            self._writer,
            on_request=self._handle_request,
            on_notification=self._handle_notification,
            name="acp-server",
        )
        self._client_caps = ClientCapabilities()
        self._sessions: dict[str, ACPSession] = {}
        self._last_results: dict[str, ACPTurnResult] = {}
        self._lock = threading.Lock()

        remote_handlers = ACPClientHandlers(
            on_update=self._forward_update,
            permission_policy=self._forward_permission,
            elicitation_handler=self._forward_elicitation,
        )
        if callable(driver_factory):
            self._driver = driver_factory(remote_handlers)
        else:
            self._driver = driver_factory
            self._driver.handlers = remote_handlers

    @property
    def peer(self) -> JSONRPCPeer:
        return self._peer

    def _forward_update(self, notification: SessionNotification) -> None:
        if not self._peer.closed:
            self._peer.notify("session/update", notification.to_wire())

    def _forward_permission(self, req: RequestPermissionRequest) -> RequestPermissionResponse:
        res = self._peer.request("session/request_permission", req.to_wire())
        if isinstance(res, dict):
            return RequestPermissionResponse.from_wire(res)
        return RequestPermissionResponse.from_wire({})

    def _forward_elicitation(self, req: ElicitationRequest) -> ElicitationResponse:
        if not (self._client_caps.elicitation.form or self._client_caps.elicitation.url):
            return ElicitationResponse(action="decline")
        res = self._peer.request("elicitation/create", req.to_wire())
        if isinstance(res, dict):
            return ElicitationResponse.from_wire(res)
        return ElicitationResponse(action="decline")

    def _get_session(self, params: JSONObject) -> ACPSession:
        sid = params.get("sessionId")
        if not isinstance(sid, str) or not sid:
            raise ACPError.invalid_params("Missing required string 'sessionId'")
        with self._lock:
            session = self._sessions.get(sid)
        if session is None:
            raise ACPError.resource_not_found(f"session://{sid}")
        return session

    def _parse_mcp_list(self, params: JSONObject, *, required: bool = False) -> list[object] | None:
        raw = params.get("mcpServers")
        if raw is None:
            if required:
                return []
            return None
        if not isinstance(raw, list):
            raise ACPError.invalid_params("'mcpServers' must be an array")
        return [mcp_server_from_wire(item) for item in raw if isinstance(item, dict)]

    def _handle_notification(self, method: str, params: JSONObject) -> None:
        if method == "session/cancel":
            sid = params.get("sessionId")
            if isinstance(sid, str) and sid:
                self._driver.cancel_session(sid)
            return
        self._driver.ext_notify(method, params)

    def _handle_request(
        self,
        method: str,
        params: JSONObject,
        cancel_ev: threading.Event,
        _req_id: RequestId,
    ) -> JSONValue:
        if method == "initialize":
            req = InitializeRequest.from_wire(params)
            self._client_caps = req.client_capabilities
            if req.client_capabilities.fs.read_text_file or req.client_capabilities.fs.write_text_file:
                self._driver.handlers.fs_handler = _RemoteFSProxy(
                    self._peer, allow_write=req.client_capabilities.fs.write_text_file
                )
            if req.client_capabilities.terminal:
                self._driver.handlers.terminal_handler = _RemoteTerminalProxy(self._peer)
            return self._driver.initialize(req).to_wire()

        if method == "authenticate":
            mid = params.get("methodId")
            if not isinstance(mid, str) or not mid:
                raise ACPError.invalid_params("authenticate requires 'methodId'")
            meta = params.get("_meta")
            return self._driver.authenticate(mid, meta=dict(meta) if isinstance(meta, dict) else None)

        if method == "logout":
            meta = params.get("_meta")
            return self._driver.logout(meta=dict(meta) if isinstance(meta, dict) else None)

        if method == "session/new":
            cwd = params.get("cwd")
            if not isinstance(cwd, str) or not cwd:
                raise ACPError.invalid_params("session/new requires 'cwd'")
            raw_dirs = params.get("additionalDirectories")
            add_dirs = [d for d in raw_dirs if isinstance(d, str)] if isinstance(raw_dirs, list) else []
            raw_mcps = params.get("mcpServers")
            mcps = [mcp_server_from_wire(m) for m in raw_mcps if isinstance(m, dict)] if isinstance(raw_mcps, list) else []
            meta = params.get("_meta")
            session = self._driver.new_session(
                cwd,
                additional_directories=add_dirs,
                mcp_servers=mcps,
                meta=dict(meta) if isinstance(meta, dict) else None,
            )
            with self._lock:
                self._sessions[session.session_id] = session
            out: JSONObject = {"sessionId": session.session_id}
            if session.modes is not None:
                out["modes"] = session.modes.to_wire()
            if session.config_options:
                out["configOptions"] = [o.to_wire() for o in session.config_options]
            return out

        if method == "session/load":
            sid = params.get("sessionId")
            cwd = params.get("cwd")
            if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
                raise ACPError.invalid_params("session/load requires 'sessionId' and 'cwd'")
            raw_dirs = params.get("additionalDirectories")
            add_dirs = [d for d in raw_dirs if isinstance(d, str)] if isinstance(raw_dirs, list) else []
            raw_mcps = params.get("mcpServers")
            mcps = [mcp_server_from_wire(m) for m in raw_mcps if isinstance(m, dict)] if isinstance(raw_mcps, list) else []
            meta = params.get("_meta")
            before_seq = len(self._sessions)
            _ = before_seq
            sent_for_sid: list[int] = [0]
            prev_on_update = self._driver.handlers.on_update

            def _counting_update(n: SessionNotification) -> None:
                if n.session_id == sid:
                    sent_for_sid[0] += 1
                self._forward_update(n)

            self._driver.handlers.on_update = _counting_update
            try:
                session = self._driver.load_session(
                    sid,
                    cwd,
                    additional_directories=add_dirs,
                    mcp_servers=mcps,
                    meta=dict(meta) if isinstance(meta, dict) else None,
                )
            finally:
                self._driver.handlers.on_update = prev_on_update
            if sent_for_sid[0] == 0:
                for upd in session.replayed_updates:
                    self._forward_update(SessionNotification(session_id=sid, update=upd))
            with self._lock:
                self._sessions[session.session_id] = session
            out = {}
            if session.modes is not None:
                out["modes"] = session.modes.to_wire()
            if session.config_options:
                out["configOptions"] = [o.to_wire() for o in session.config_options]
            return out

        if method == "session/resume":
            sid = params.get("sessionId")
            cwd = params.get("cwd")
            if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
                raise ACPError.invalid_params("session/resume requires 'sessionId' and 'cwd'")
            raw_dirs = params.get("additionalDirectories")
            add_dirs = [d for d in raw_dirs if isinstance(d, str)] if isinstance(raw_dirs, list) else []
            raw_mcps = params.get("mcpServers")
            mcps = [mcp_server_from_wire(m) for m in raw_mcps if isinstance(m, dict)] if isinstance(raw_mcps, list) else None
            meta = params.get("_meta")
            session = self._driver.resume_session(
                sid,
                cwd,
                additional_directories=add_dirs,
                mcp_servers=mcps,
                meta=dict(meta) if isinstance(meta, dict) else None,
            )
            with self._lock:
                self._sessions[session.session_id] = session
            out = {}
            if session.modes is not None:
                out["modes"] = session.modes.to_wire()
            if session.config_options:
                out["configOptions"] = [o.to_wire() for o in session.config_options]
            return out

        if method == "session/list":
            cwd_raw = params.get("cwd")
            cursor_raw = params.get("cursor")
            meta = params.get("_meta")
            return self._driver.list_sessions(
                cwd=cwd_raw if isinstance(cwd_raw, str) else None,
                cursor=cursor_raw if isinstance(cursor_raw, str) else None,
                meta=dict(meta) if isinstance(meta, dict) else None,
            ).to_wire()

        if method == "session/fork":
            sid = params.get("sessionId")
            cwd = params.get("cwd")
            if not isinstance(sid, str) or not sid or not isinstance(cwd, str) or not cwd:
                raise ACPError.invalid_params("session/fork requires 'sessionId' and 'cwd'")
            raw_dirs = params.get("additionalDirectories")
            add_dirs = [d for d in raw_dirs if isinstance(d, str)] if isinstance(raw_dirs, list) else []
            raw_mcps = params.get("mcpServers")
            mcps = [mcp_server_from_wire(m) for m in raw_mcps if isinstance(m, dict)] if isinstance(raw_mcps, list) else None
            meta = params.get("_meta")
            forked = self._driver.fork_session(
                sid,
                cwd,
                additional_directories=add_dirs,
                mcp_servers=mcps,
                meta=dict(meta) if isinstance(meta, dict) else None,
            )
            with self._lock:
                self._sessions[forked.session_id] = forked
            out = {"sessionId": forked.session_id}
            if forked.modes is not None:
                out["modes"] = forked.modes.to_wire()
            if forked.config_options:
                out["configOptions"] = [o.to_wire() for o in forked.config_options]
            return out

        if method == "session/close":
            session = self._get_session(params)
            with self._lock:
                _ = self._sessions.pop(session.session_id, None)
            session.close()
            return {}

        if method == "session/delete":
            sid = params.get("sessionId")
            if not isinstance(sid, str) or not sid:
                raise ACPError.invalid_params("session/delete requires 'sessionId'")
            with self._lock:
                existing = self._sessions.pop(sid, None)
            if existing is not None:
                existing.delete()
            else:
                self._driver.delete_session(sid)
            return {}

        if method == "session/set_mode":
            session = self._get_session(params)
            mode_id = params.get("modeId")
            if not isinstance(mode_id, str) or not mode_id:
                raise ACPError.invalid_params("session/set_mode requires 'modeId'")
            session.set_mode(mode_id)
            return {}

        if method == "session/set_model":
            session = self._get_session(params)
            model_id = params.get("modelId")
            if not isinstance(model_id, str) or not model_id:
                raise ACPError.invalid_params("session/set_model requires 'modelId'")
            session.set_model(model_id)
            return {}

        if method == "session/set_config_option":
            session = self._get_session(params)
            cfg_id = params.get("configId")
            val = params.get("value")
            if not isinstance(cfg_id, str) or not cfg_id or not isinstance(val, (str, bool)):
                raise ACPError.invalid_params("session/set_config_option requires 'configId' and str|bool 'value'")
            opts = session.set_config_option(cfg_id, val)
            return {"configOptions": [o.to_wire() for o in opts]}

        if method == "session/prompt":
            session = self._get_session(params)
            raw_prompt = params.get("prompt")
            if not isinstance(raw_prompt, list):
                raise ACPError.invalid_params("session/prompt requires 'prompt' array")
            blocks = [content_block_from_wire(b) for b in raw_prompt if isinstance(b, dict)]
            meta = params.get("_meta")
            stream = session.prompt_stream(blocks, meta=dict(meta) if isinstance(meta, dict) else None)
            # Watch cancel_ev (`$/cancel_request`) while draining stream
            cancel_dispatched = False
            while True:
                if cancel_ev.is_set() and not cancel_dispatched:
                    cancel_dispatched = True
                    stream.cancel()
                try:
                    ev = stream.next_event(timeout=0.05)
                except queue.Empty:
                    continue
                if ev is None:
                    break
                if ev.kind == "stop":
                    break
            result = stream.result()
            with self._lock:
                self._last_results[session.session_id] = result
            acp_usage = result.acp_usage
            if acp_usage is None and result.usage.total_tokens > 0:
                acp_usage = ACPUsage.from_wirecap_usage(result.usage)
            return PromptResponse(
                stop_reason=result.stop_reason,
                usage=acp_usage,
                meta=result.meta,
            ).to_wire()

        # ---- TaskSolver Superset Extension Methods ---------------------------
        if method == "_tasksolver/status":
            with self._lock:
                sids: list[JSONValue] = [s for s in sorted(self._sessions.keys())]
            status_out: JSONObject = {
                "backend": self._driver.backend_name,
                "activeSessions": sids,
            }
            return status_out

        if method == "_tasksolver/steer":
            session = self._get_session(params)
            text = params.get("text")
            if not isinstance(text, str):
                raise ACPError.invalid_params("_tasksolver/steer requires 'text'")
            session.steer(text)
            return {}

        if method == "_tasksolver/system_message":
            session = self._get_session(params)
            text = params.get("text")
            if not isinstance(text, str):
                raise ACPError.invalid_params("_tasksolver/system_message requires 'text'")
            msg_id = session.send_system_message(text)
            return {"messageId": msg_id}

        if method == "_tasksolver/turn_telemetry":
            sid = params.get("sessionId")
            if not isinstance(sid, str):
                raise ACPError.invalid_params("_tasksolver/turn_telemetry requires 'sessionId'")
            with self._lock:
                last = self._last_results.get(sid)
            if last is None:
                raise ACPError.resource_not_found(f"telemetry://{sid}")
            u = last.usage
            return {
                "sessionId": sid,
                "stopReason": last.stop_reason,
                "model": last.model,
                "mode": last.mode,
                "totalCostUsd": last.total_cost_usd,
                "capturePath": last.capture_path,
                "turnsCount": len(last.turns),
                "usage": {
                    "inputTokens": u.input_tokens,
                    "cachedInputTokens": u.cached_input_tokens,
                    "outputTokens": u.output_tokens,
                    "reasoningOutputTokens": u.reasoning_output_tokens,
                    "totalTokens": u.total_tokens,
                },
            }

        return self._driver.ext_request(method, params)

    def start(self) -> None:
        self._peer.start()

    def serve_forever(self) -> None:
        self._peer.start()
        try:
            _ = self._peer.wait_closed()
        finally:
            self.close()

    def close(self) -> None:
        self._peer.close()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for s in sessions:
            try:
                s.close()
            except Exception:
                pass
        self._driver.close()
