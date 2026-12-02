"""Native ACP v1 client driver for Google Antigravity (``agy acp``) with ``wirecap`` capture.

Launches TaskSolver's linked ``vendor/agy --app_data_dir=... acp`` host over stdio JSON-RPC 2.0
with ``libagy.so``'s Go register-ABI capture books active, combining full native ACP v1 session
management (inline images, embedded resources, modes, models, config options, permissions,
elicitation, ``session/load`` history replay, ``session/cancel``) with authoritative ``genai_turn``
capture and ``PreInvocation`` ``SystemMessageChannel`` delivery.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from wirecap.runtime.acp import (
    ACPClientHandlers,
    ACPMcpServer,
    ACPSession,
    PermissionPolicy,
    SessionSetupState,
    SessionUpdate,
    SubprocessACPDriver,
    mcp_servers_to_acp,
)
from wirecap.runtime.mcp import MCPServers
from wirecap.types import JSONObject

from . import conversations as _conv
from ._env import _vendored, linked_argv, linked_env
from .system_messages import SystemMessageChannel

_VENDOR_AGY = _vendored("vendor/agy", "../vendor/agy")


class AgyACPDriver(SubprocessACPDriver):
    """ACP-superset driver over bundled linked ``agy acp``."""

    def __init__(
        self,
        *,
        model: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        timeout: float = 300.0,
        mcp_servers: MCPServers | None = None,
        agy_bin: str | None = None,
        data_dir: str | None = None,
        app_data_dir: str | None = None,
        account: str | None = None,
        isolated_auth: bool | None = None,
        trust: bool = True,
        extra_flags: Sequence[str] | None = None,
        extra_env: Mapping[str, str | None] | None = None,
        capture: bool | str | os.PathLike[str] = True,
        enable_system_messages: bool = True,
        system_prompt: str | None = None,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy = "allow_once",
        mode: str | None = None,
        effort: str | None = None,
    ) -> None:
        agy = agy_bin or _VENDOR_AGY
        if not os.path.isfile(agy):
            raise FileNotFoundError(
                f"the agy host is not built: {agy}; rebuild it with `python -m "
                "tasksolver.reconstruct --agy` (`pixi reinstall tasksolver` in a checkout)"
            )
        ws = _conv.ensure_git_workspace(str(Path(workspace)) if workspace is not None else None)
        cap_path = ""
        if capture:
            if isinstance(capture, (str, os.PathLike)):
                cap_path = str(Path(capture).resolve())
                os.makedirs(os.path.dirname(cap_path), exist_ok=True)
                open(cap_path, "w").close()
            else:
                fd, cap_path = tempfile.mkstemp(prefix="agy-acp-", suffix=".jsonl", dir=ws)
                os.close(fd)

        resolved_app_dir = _conv.resolve_app_data_dir(app_data_dir, home=data_dir, account=account)
        _home, env_ovr = _conv.scope_for_run(
            ws,
            data_dir,
            trust=trust,
            app_data_dir=resolved_app_dir,
            isolated_auth=isolated_auth,
            account=account,
        )

        self._sysmsg_channel: SystemMessageChannel | None = None
        hook_env: dict[str, str] = {}
        if enable_system_messages:
            self._sysmsg_channel = SystemMessageChannel(ws)
            hook_env = self._sysmsg_channel.start()

        merged_extra: dict[str, str | None] = {**env_ovr, **hook_env, **(extra_env or {})}
        if "HOME" in env_ovr:
            merged_extra["HOME"] = env_ovr["HOME"]

        env = linked_env(capture=cap_path or os.devnull, extra_env=merged_extra)
        env.pop("WIRE_MP_BOOT_FD", None)
        if not capture:
            env["AGY_PROC_ENABLE"] = "0"
            env["WIRE_ENABLE"] = "0"

        agy_args = [f"--app_data_dir={resolved_app_dir}", "acp", *(extra_flags or ())]
        argv = linked_argv(agy, agy_args, env=env)

        effective_handlers = handlers or ACPClientHandlers.local_defaults(
            workspace=ws,
            permission_policy=permission_policy,
        )
        self._default_workspace = ws
        self._default_mcp = mcp_servers_to_acp(mcp_servers)
        self._default_model = model
        self._default_mode = mode
        self._default_effort = effort
        self._system_prompt = system_prompt

        super().__init__(
            argv,
            cwd=ws,
            env=env,
            handlers=effective_handlers,
            timeout=timeout,
            capture_path=cap_path,
            capture_turn_kind="genai_turn",
            backend_name="agy",
        )

    def _merged_mcps(self, mcp_servers: Sequence[ACPMcpServer] | None) -> list[ACPMcpServer]:
        by_name: dict[str, ACPMcpServer] = {m.name: m for m in self._default_mcp}
        for m in (mcp_servers or ()):
            by_name[m.name] = m
        return list(by_name.values())

    def _with_agy_meta(self, meta: JSONObject | None) -> JSONObject | None:
        if not self._system_prompt:
            return meta
        merged: JSONObject = dict(meta) if meta else {}
        agy_meta_raw = merged.get("antigravity")
        agy_meta: JSONObject = dict(agy_meta_raw) if isinstance(agy_meta_raw, dict) else {}
        agy_meta.setdefault("systemPrompt", {"append": self._system_prompt})
        merged["antigravity"] = agy_meta
        return merged

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        return super()._create_session(
            cwd,
            additional_directories=additional_directories,
            mcp_servers=self._merged_mcps(mcp_servers),
            meta=self._with_agy_meta(meta),
        )

    def _load_session_raw(
        self,
        session_id: str,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> tuple[SessionSetupState, list[SessionUpdate]]:
        return super()._load_session_raw(
            session_id,
            cwd,
            additional_directories=additional_directories,
            mcp_servers=self._merged_mcps(mcp_servers),
            meta=self._with_agy_meta(meta),
        )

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
        return super().new_session(
            cwd or self._default_workspace,
            additional_directories=additional_directories,
            mcp_servers=mcp_servers,
            mode=mode if mode is not None else self._default_mode,
            model=model if model is not None else self._default_model,
            effort=effort if effort is not None else self._default_effort,
            meta=meta,
        )

    def send_system_message(self, session_id: str, text: str) -> str:
        if self._sysmsg_channel is None:
            raise RuntimeError("System message injection is disabled on this AgyACPDriver")
        return self._sysmsg_channel.send(text, conversation_id=session_id)

    def close(self) -> None:
        try:
            super().close()
        finally:
            if self._sysmsg_channel is not None:
                self._sysmsg_channel.close()


ACPClient = AgyACPDriver
