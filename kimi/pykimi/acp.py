"""Native ACP v1 client driver for Moonshot's Kimi Code (``kimi acp``) with ``wirecap`` capture.

Kimi Code's bundled ``main.mjs`` includes ``@moonshot-ai/acp-server`` and ``@agentclientprotocol/sdk``
inline alongside TaskSolver's wiretap hooks. Launching ``node main.mjs acp`` speaks native ACP v1
over stdio while ``wirecap_node.node`` writes authoritative ``kimi_turn`` events to ``capture_path``.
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
from wirecap.runtime.workspace import ensure_git_workspace
from wirecap.types import JSONObject

from ._env import KIMI_MAIN, linked_env, node_bin
from .config import trust_workspace

KIMI_CODE_BASE_URL = "https://api.kimi.com/coding"


class KimiACPDriver(SubprocessACPDriver):
    """ACP-superset driver over bundled ``kimi acp`` + ``wirecap_node.node`` capture."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str | None = None,
        workspace: str | os.PathLike[str] | None = None,
        timeout: float = 300.0,
        mcp_servers: MCPServers | None = None,
        kimi_home: str | os.PathLike[str] | None = None,
        kimi_bin: str | None = None,
        base_url: str = KIMI_CODE_BASE_URL,
        provider_type: str = "anthropic",
        extra_env: Mapping[str, str] | None = None,
        extra_flags: Sequence[str] | None = None,
        capture: bool | str | os.PathLike[str] = True,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy = "allow_once",
        mode: str | None = None,
        effort: str | None = None,
    ) -> None:
        ws = ensure_git_workspace(str(Path(workspace)) if workspace is not None else None)
        home_str = str(Path(kimi_home).resolve()) if kimi_home is not None else None
        _ = trust_workspace(ws, home=home_str)

        cap_path = ""
        if capture:
            if isinstance(capture, (str, os.PathLike)):
                cap_path = str(Path(capture).resolve())
                os.makedirs(os.path.dirname(cap_path), exist_ok=True)
                open(cap_path, "w").close()
            else:
                fd, cap_path = tempfile.mkstemp(prefix="kimi-acp-", suffix=".jsonl", dir=ws)
                os.close(fd)

        merged_extra: dict[str, str] = dict(extra_env or {})
        effective_key = api_key or merged_extra.get("KIMI_MODEL_API_KEY") or os.environ.get("MOONSHOT_API_KEY")
        if effective_key:
            merged_extra.setdefault("KIMI_MODEL_API_KEY", effective_key)
            merged_extra.setdefault("KIMI_MODEL_BASE_URL", base_url)
            merged_extra.setdefault("KIMI_MODEL_PROVIDER_TYPE", provider_type)

        env = linked_env(
            cap_path or os.devnull,
            extra_env=merged_extra,
            kimi_home=home_str,
            model=model,
        )
        env.pop("WIRE_MP_BOOT_FD", None)
        if not capture:
            env["WIRE_ENABLE"] = "0"

        if not kimi_bin and not os.path.isfile(KIMI_MAIN):
            raise FileNotFoundError(f"Kimi bundle not found: {KIMI_MAIN}; run pixi install")
        argv = ([kimi_bin, "acp"] if kimi_bin else [node_bin(), KIMI_MAIN, "acp"]) + list(extra_flags or ())

        effective_handlers = handlers or ACPClientHandlers.local_defaults(
            workspace=ws,
            permission_policy=permission_policy,
        )
        self._default_workspace = ws
        self._kimi_home = home_str
        self._default_mcp = mcp_servers_to_acp(mcp_servers)
        self._default_model = model
        self._default_mode = mode
        self._default_effort = effort

        super().__init__(
            argv,
            cwd=ws,
            env=env,
            handlers=effective_handlers,
            timeout=timeout,
            capture_path=cap_path,
            capture_turn_kind="kimi_turn",
            backend_name="kimi-code",
        )

    def _merged_mcps(self, mcp_servers: Sequence[ACPMcpServer] | None) -> list[ACPMcpServer]:
        by_name: dict[str, ACPMcpServer] = {m.name: m for m in self._default_mcp}
        for m in (mcp_servers or ()):
            by_name[m.name] = m
        return list(by_name.values())

    def _create_session(
        self,
        cwd: str,
        *,
        additional_directories: Sequence[str] = (),
        mcp_servers: Sequence[ACPMcpServer] = (),
        meta: JSONObject | None = None,
    ) -> SessionSetupState:
        _ = trust_workspace(cwd, home=self._kimi_home)
        return super()._create_session(
            cwd,
            additional_directories=additional_directories,
            mcp_servers=self._merged_mcps(mcp_servers),
            meta=meta,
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
        _ = trust_workspace(cwd, home=self._kimi_home)
        return super()._load_session_raw(
            session_id,
            cwd,
            additional_directories=additional_directories,
            mcp_servers=self._merged_mcps(mcp_servers),
            meta=meta,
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
            model=model,
            effort=effort if effort is not None else self._default_effort,
            meta=meta,
        )


ACPClient = KimiACPDriver
