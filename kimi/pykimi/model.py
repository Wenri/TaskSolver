"""KimiCodeModel — a TaskSolver-contract backend that drives the (linked) kimi-code CLI.

The kimi subclass of :class:`tasksolver.cli_backend.CLIBackendModel`, sibling of
``pycodex.CodexModel`` / ``pyagy.AgyModel``: shells out to ``kimi -p`` in a git workspace and
returns the decoded turn, while :meth:`acp_client` and :meth:`acp_session` expose Kimi Code's
full native ACP v1 server (``kimi acp``) with ``wirecap`` capture attached.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Unpack

from tasksolver.cli_backend import CLIBackendModel, CLIPayload, string_prompt
from tasksolver.common import ResponseMetadata, TaskSpec
from wirecap.runtime.acp import ACPClientHandlers, PermissionPolicy
from wirecap.runtime.mcp import MCPServers
from wirecap.runtime.workspace import ensure_git_workspace

from .client import AskOptions, KimiResponse, Session, SessionOptions, ask_many as _kimi_ask_many

if TYPE_CHECKING:
    from .acp import KimiACPDriver

#: The Anthropic-compatible coding endpoint the harness drives (kimi-code's env-family default
#: target); override per-model with ``base_url=``/``provider_type=``.
KIMI_CODE_BASE_URL = "https://api.kimi.com/coding"


class KimiCodeModel(CLIBackendModel[KimiResponse]):
    backend_label = "kimi-code"
    command_label = "kimi -p"
    generic_model_aliases = ("kimi-code",)
    no_output_hint = ("Ensure a model is defined (MOONSHOT_API_KEY / api_key= for the env-family "
                      "route, or `kimi login`) and the vendored bundle is built (`pixi install`).")
    #: NOTE pykimi.ask_many is SEQUENTIAL (one fixed capture path per workspace), so
    #: many_rough_guesses(num_threads=n) costs n x wall time here, like codex.
    _client_ask_many = staticmethod(_kimi_ask_many)

    def __init__(self, api_key: str | None = None, task: TaskSpec | None = None,
                 model: str | None = None, workspace: str | None = None,
                 timeout: float = 300, mcp_servers: MCPServers | None = None,
                 kimi_home: str | None = None, base_url: str = KIMI_CODE_BASE_URL,
                 provider_type: str = "anthropic", yolo: bool = False, *,
                 effort: str | None = None, thinking: str | bool | None = None,
                 system_prompt: str | None = None,
                 session_id: str | None = None, continue_latest: bool = False,
                 multi_turn: bool = False,
                 extra_flags: Sequence[str] | None = None,
                 extra_env: Mapping[str, str] | None = None) -> None:
        if yolo:
            raise ValueError(
                "yolo=True is not usable with this backend: kimi-code rejects --yolo in print "
                "mode, and print mode already auto-approves every tool call.")
        super().__init__(api_key=api_key, task=task, model=model)
        if system_prompt:
            workspace = ensure_git_workspace(workspace, instructions=system_prompt)
        self.workspace = workspace
        self.timeout = timeout
        self.mcp_servers = mcp_servers
        self.kimi_home = kimi_home
        self.base_url = base_url
        self.provider_type = provider_type
        self.yolo = False
        self.effort = effort or (
            ("off" if thinking is False else ("high" if thinking is True else thinking))
            if thinking is not None else None
        )
        self.system_prompt = system_prompt
        self.session_id = session_id
        self.continue_latest = continue_latest
        self.multi_turn = bool(multi_turn or session_id or continue_latest)
        self.extra_flags = list(extra_flags or ())
        self.extra_env = dict(extra_env or {})

    def _sample(self, payload: CLIPayload, n_choices: int) -> list[KimiResponse]:
        return self._client_ask_many(string_prompt(payload), n_choices, **self._call_kwargs(payload))

    def _call_kwargs(self, payload: CLIPayload) -> AskOptions:
        kw: AskOptions = {"workspace": payload.get("workspace") or self.workspace,
                          "model": self.model, "timeout": self.timeout}
        if self.mcp_servers:
            kw["mcp_servers"] = self.mcp_servers
        if self.kimi_home:
            kw["kimi_home"] = self.kimi_home
        if self.session_id:
            kw["session_id"] = self.session_id
        elif self.continue_latest:
            kw["continue_latest"] = True
        if self.extra_flags:
            kw["extra_flags"] = list(self.extra_flags)
        env: dict[str, str] = dict(self.extra_env)
        if self.api_key:
            env.setdefault("KIMI_MODEL_API_KEY", self.api_key)
            env.setdefault("KIMI_MODEL_BASE_URL", self.base_url)
            env.setdefault("KIMI_MODEL_PROVIDER_TYPE", self.provider_type)
        if self.effort:
            env.setdefault("KIMI_MODEL_THINKING_EFFORT", self.effort)
        if env:
            kw["extra_env"] = env
        return kw

    def _finish(self, r: KimiResponse) -> ResponseMetadata:
        res = super()._finish(r)
        reasoning = "\n\n".join(
            think for t in r.turns
            if isinstance(think := t.get("reasoning"), str) and think
        )
        res["explicit_reasoning_output"] = reasoning or None
        if self.multi_turn and self.session_id is None and r.session_id:
            self.session_id = r.session_id
        res["session_id"] = r.session_id
        res["capture_path"] = r.capture_path
        res["timed_out"] = r.timed_out
        res["turns"] = r.turns
        return res

    def session(self, **kwargs: Unpack[SessionOptions]) -> Session:
        """Create a persistent shell-mode :class:`pykimi.Session` inheriting model settings."""
        base = self._call_kwargs({"prompt": ""})
        opts: SessionOptions = {
            "model": base.get("model"),
            "workspace": base.get("workspace"),
            "timeout": self.timeout,
        }
        if "mcp_servers" in base:
            opts["mcp_servers"] = base["mcp_servers"]
        if "kimi_home" in base:
            opts["kimi_home"] = base["kimi_home"]
        if "extra_env" in base:
            opts["extra_env"] = base["extra_env"]
        if "extra_flags" in base:
            opts["extra_flags"] = base["extra_flags"]
        if self.session_id:
            opts["session_id"] = self.session_id
        elif self.continue_latest:
            opts["continue_latest"] = True
        opts.update(kwargs)
        return Session(**opts)

    def _default_acp_session_id(self) -> str | None:
        return self.session_id

    def acp_client(
        self,
        *,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy | None = None,
        mode: str | None = None,
    ) -> KimiACPDriver:
        """Create a native ACP v1 client (:class:`KimiACPDriver`) over bundled ``kimi acp``."""
        from .acp import KimiACPDriver

        return KimiACPDriver(
            api_key=self.api_key,
            model=self.model,
            workspace=self.workspace,
            timeout=self.timeout,
            mcp_servers=self.mcp_servers,
            kimi_home=self.kimi_home,
            base_url=self.base_url,
            provider_type=self.provider_type,
            extra_env=self.extra_env,
            handlers=handlers,
            permission_policy=permission_policy or "allow_once",
            mode=mode,
            effort=self.effort,
        )
