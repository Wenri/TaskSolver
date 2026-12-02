"""
General agents class
"""

from __future__ import annotations

from abc import abstractmethod
from collections.abc import Callable, Sequence
from os import PathLike
from typing import TYPE_CHECKING, Final, Protocol, Self, cast
import os
import pickle

from bson import ObjectId
from loguru import logger
from wirecap.runtime.mcp import MCPServers

from .common import AgentCompletion, CompletionAnswer, ParsedAnswer, Question, TaskSpec
from .event import EventCollection, EvaluateEvent, FeedbackEvent, InteractEvent, ThinkEvent
from .keychain import KeyChain
from .provider_types import BackendResult

if TYPE_CHECKING:
    from wirecap.runtime.acp import (
        ACPBackendDriver,
        ACPClientHandlers,
        ACPMcpServer,
        ACPServer,
        ListSessionsResponse,
        PermissionPolicy,
    )
    from .acp import TaskSolverACPSession


class ModelBackend(Protocol):
    def run_once(self, question: Question, max_tokens: int = 1000) -> BackendResult: ...
    def rough_guess(self, question: Question, max_tokens: int = 1000) -> BackendResult: ...


class BackendFactory(Protocol):
    def __call__(self, api_key: str | None, task: TaskSpec, **options: object) -> ModelBackend: ...


def _backend(factory: object, api_key: str | None, task: TaskSpec,
             options: dict[str, object]) -> ModelBackend:
    # backend_options deliberately follows the selected provider's constructor API.
    # Its constructor validates names and values at this dynamic dispatch boundary.
    return cast(BackendFactory, factory)(api_key, task, **options)


class Agent(object):
    def __init__(self, api_key: str | KeyChain | None, task:TaskSpec,
                 vision_model:str="gpt-4-vision-preview",
                 followup_func: Callable[[Agent], Question] | None = None,
                 session_token: str | None = None, *,
                 mcp_servers: MCPServers | None = None,
                 workspace: str | None = None,
                 chat:bool=False,
                 backend_options: dict[str, object] | None = None) -> None:
        """
        Args:
            api_key: openAI/Claude api key (None: the CLI backends' own login)
            task: Task specification for this agent
            vision_model: string identifier to the vision model used.
            chat: run an agent-runtime backend (claude-code, codex, agy) as a plain chat call —
                no MCP servers or injected context, thinking off or lowest, and no tools except
                agy's read_file for its image files (see ``tasksolver.cli_backend``). The HTTP
                backends are chat calls already; kimi-code has no chat mode.
            backend_options: extra keyword arguments for a CLI backend's constructor (e.g.
                ``effort``, ``thinking``, ``system_prompt``, ``timeout``).
        """
        self.visual_interface: ModelBackend
        self.followup_func = followup_func
        self.api_key = api_key # if this is a string, then
        self.vision_model = vision_model
        self.task = task
        # MCP servers ({name: {command, args, env}}) and a working directory for
        # the CLI-subprocess backends (claude-code, agy, codex). Other backends
        # cannot honor them, so passing either with one raises below.
        self.mcp_servers = mcp_servers
        self.workspace = workspace
        self.chat = chat
        backend_options = dict(backend_options or {})

        '''
        # # TODO: Add your own model here
        # elif vision_model == "{model_id of your model}":
        #     logger.info(f"creating {Name of your model}-based agent of type: {vision_model}")
        #     self.visual_interface = YourModel(task=task, model=vision_model)
        '''

        if vision_model in ('gpt-4-vision-preview', 'gpt-4', 'gpt-4-turbo', 'gpt-4o-mini', "gpt-4o", "o1-preview", "o1-mini", 'o3-mini', 'o1'):
            from .gpt4v import GPTModel

            # using the open ai key.
            logger.info(f"creating GPT-based agent of type: {vision_model}")
            if isinstance(api_key, KeyChain):
                api_key = api_key["openai"]
            self.visual_interface = GPTModel(api_key, task, model=vision_model)

        elif vision_model in ("claude-3-5-sonnet-latest", "claude-3-haiku-latest", "claude-3-5-haiku-latest", "claude-3-opus-latest", 'claude-3-7-sonnet-latest', "claude-3.7-sonnet-latest", "claude-sonnet-4-5", "claude-sonnet-4-6", "claude-opus-4-7", "claude-haiku-4-5", "claude-opus-4-5"):
            from .claude import ClaudeModel

            # using the claude key.
            logger.info(f"creating Claude-based agent of type: {vision_model}")
            if isinstance(api_key, KeyChain):
                api_key = api_key["claude"]
            self.visual_interface = ClaudeModel(api_key, task, model=vision_model)

        elif vision_model in ("claude-code", "claude-agent") or vision_model.startswith(("claude-code-", "claude-agent-")):
            from .claude_code import ClaudeCodeModel

            logger.info(f"creating Claude Agent SDK-based agent of type: {vision_model}")
            claude_alias: Final = vision_model.replace("claude-agent", "claude-code", 1)
            # Support stable BlenderGym-facing model_ids while still targeting
            # the names accepted by the local Claude Code CLI.
            _CLAUDE_CODE_ALIASES = {
                "claude-code": None,
                "claude-code-sonnet": "sonnet",
                "claude-code-opus": "opus",
                "claude-code-haiku": "claude-haiku-4-5",
                "claude-code-fable": "fable",
                "claude-code-haiku-4-5": "claude-haiku-4-5",
                "claude-code-fable-5": "claude-fable-5",
                "claude-code-sonnet-4-5": "claude-sonnet-4-5",
                "claude-code-sonnet-4-6": "claude-sonnet-4-6",
                "claude-code-opus-4-5": "claude-opus-4-5",
                "claude-code-opus-4-7": "claude-opus-4-7",
            }
            if claude_alias in _CLAUDE_CODE_ALIASES:
                model = _CLAUDE_CODE_ALIASES[claude_alias]
            else:
                suffix = claude_alias[len("claude-code-"):]
                if suffix.startswith(("sonnet-", "opus-", "haiku-", "fable-")):
                    # e.g. "claude-code-sonnet-4-6" -> "claude-sonnet-4-6"
                    model = "claude-" + suffix
                else:
                    supported = ", ".join(sorted(_CLAUDE_CODE_ALIASES))
                    raise ValueError(
                        f"Unsupported Claude Code model alias: {vision_model}. "
                        "Use a complete family-qualified alias such as "
                        "`claude-code-sonnet-4-6`, `claude-code-opus-4-7`, "
                        "or `claude-code-fable-5`; "
                        f"supported built-in aliases: {supported}."
                    )
            if isinstance(api_key, KeyChain):
                api_key = api_key.keys.get("claude")
            if isinstance(api_key, str) and (os.sep in api_key or api_key.endswith(".txt")):
                api_key = None
            self.visual_interface = _backend(ClaudeCodeModel, api_key, task, {
                "model": model, "mcp_servers": mcp_servers, "workspace": workspace,
                "chat": chat, **backend_options})

        elif vision_model in ("agy", "antigravity") or vision_model.startswith("agy-"):
            from pyagy import AgyModel

            logger.info(f"creating Antigravity agy CLI-based agent of type: {vision_model}")
            # `agy` / `antigravity` -> let agy pick its default model;
            # `agy-<model>` -> `agy --model <model>` (suffix passed through verbatim,
            # e.g. `agy-gemini-3-pro`). No API key: agy reuses the local
            # ~/.gemini/antigravity-cli/ login.
            model = None if vision_model in ("agy", "antigravity") else vision_model[len("agy-"):]
            if model == "":
                raise ValueError(
                    f"Empty agy model suffix in {vision_model!r}; use `agy` or "
                    "`agy-<model>` (e.g. `agy-gemini-3-pro`)."
                )
            self.visual_interface = _backend(AgyModel, None, task, {
                "model": model, "timeout": 1800, "workspace": workspace,
                "mcp_servers": mcp_servers, "chat": chat, **backend_options})

        elif vision_model == "codex" or vision_model.startswith("codex-"):
            from pycodex import CodexModel

            logger.info(f"creating Codex SDK-based agent of type: {vision_model}")
            # `codex` -> SDK default model; `codex-<model>` -> SDK model selection
            # (e.g. `codex-gpt-5-codex`).
            sdk_transport: Final = vision_model == "codex-sdk" or vision_model.startswith("codex-sdk-")
            codex_prefix: Final = "codex-sdk" if sdk_transport else "codex"
            model = None if vision_model == codex_prefix else vision_model[len(codex_prefix) + 1:]
            if model == "":
                raise ValueError(
                    f"Empty codex model suffix in {vision_model!r}; use `codex` or "
                    "`codex-<model>` (e.g. `codex-gpt-5-codex`)."
                )
            # An explicit key (or KeyChain["openai"]) is forwarded as OPENAI_API_KEY;
            # otherwise fall back to the environment, else codex's own login
            # (~/.codex/auth.json). KeyChain.add_key stores the literal path string when
            # the credentials file is missing, so path-shaped values count as absent.
            if isinstance(api_key, KeyChain):
                api_key = api_key.keys.get("openai")
            if isinstance(api_key, str) and (os.sep in api_key or api_key.endswith(".txt")):
                api_key = None
            if not api_key:
                api_key = os.environ.get("OPENAI_API_KEY") or None
            self.visual_interface = _backend(CodexModel, api_key, task, {
                "model": model, "timeout": 1800, "transport": "sdk", "workspace": workspace,
                "mcp_servers": mcp_servers, "chat": chat, **backend_options})

        elif vision_model == "kimi-code" or vision_model.startswith("kimi-code-"):
            from pykimi import KimiCodeModel

            logger.info(f"creating Kimi Code CLI-based agent of type: {vision_model}")
            # `kimi-code` -> the CLI's default model; `kimi-code-<model>` -> the env-family
            # model definition KIMI_MODEL_NAME=<model> (e.g. `kimi-code-k3`). Distinct from the
            # HTTP adapter ids (`kimi2-6`/`kimi-k2.7-code`/...), which stay on KimiModel.
            model = None if vision_model == "kimi-code" else vision_model[len("kimi-code-"):]
            if model == "":
                raise ValueError(
                    f"Empty kimi-code model suffix in {vision_model!r}; use `kimi-code` or "
                    "`kimi-code-<model>` (e.g. `kimi-code-k3`)."
                )
            # An explicit key (or KeyChain["moonshot"]) feeds the env-family model definition
            # (KIMI_MODEL_API_KEY); otherwise fall back to MOONSHOT_API_KEY, else the CLI's own
            # login/config in $KIMI_CODE_HOME. Path-shaped KeyChain values count as absent,
            # like the codex branch above.
            if isinstance(api_key, KeyChain):
                api_key = api_key.keys.get("moonshot")
            if isinstance(api_key, str) and (os.sep in api_key or api_key.endswith(".txt")):
                api_key = None
            if not api_key:
                api_key = os.environ.get("MOONSHOT_API_KEY") or None
            if chat:
                raise ValueError("kimi-code has no chat mode; use the HTTP Kimi backend "
                                 "(e.g. `kimi2-6`) for plain chat calls")
            self.visual_interface = _backend(KimiCodeModel, api_key, task, {
                "model": model, "timeout": 1800, "workspace": workspace,
                "mcp_servers": mcp_servers, **backend_options})

        elif vision_model in ('qwen3', 'qwen3-5', 'qwen3-6'):
            from .vllm import VLLMModel, resolve_qwen3_api_key, resolve_qwen3_base_url, resolve_qwen3_model_name, resolve_qwen3_builtin_endpoint

            if isinstance(api_key, KeyChain):
                if 'vllm' in api_key.keys:
                    resolved_api_key = resolve_qwen3_api_key(api_key["vllm"])
                else:
                    resolved_api_key = resolve_qwen3_api_key()
            else:
                resolved_api_key = resolve_qwen3_api_key(api_key)

            builtin_endpoint = resolve_qwen3_builtin_endpoint(vision_model)
            if builtin_endpoint is not None:
                resolved_base_url = builtin_endpoint["base_url"]
                resolved_model = builtin_endpoint["model"]
            else:
                resolved_base_url = resolve_qwen3_base_url()
                resolved_model = resolve_qwen3_model_name(resolved_base_url)

            if not resolved_api_key:
                raise ValueError(f"{vision_model} requires a vLLM API key. Set VLLM_API_KEY or provide system/credentials/vllm_api.txt.")
            if not resolved_base_url:
                raise ValueError(
                    f"{vision_model} requires an OpenAI-compatible vLLM base URL. "
                    "Set QWEN3_OPENAI_BASE_URL, QWEN3_BASE_URL, VLLM_OPENAI_BASE_URL, or VLLM_BASE_URL."
                )

            logger.info(f"creating vLLM-based agent of type: {resolved_model} @ {resolved_base_url}")
            self.visual_interface = VLLMModel(
                api_key=resolved_api_key,
                task=task,
                model=resolved_model,
                base_url=resolved_base_url,
            )

        elif vision_model in ("kimi2-6", "kimi-k2.7-code", "kimi2-7", "k2p7"):
            from .kimi import KIMI_BASE_URL, KimiModel, resolve_moonshot_api_key, resolve_moonshot_model_name

            if isinstance(api_key, KeyChain):
                if "moonshot" in api_key.keys:
                    resolved_api_key = resolve_moonshot_api_key(api_key["moonshot"])
                else:
                    resolved_api_key = resolve_moonshot_api_key()
            else:
                resolved_api_key = resolve_moonshot_api_key(api_key)

            if not resolved_api_key:
                raise ValueError(
                    f"{vision_model} requires MOONSHOT_API_KEY. "
                    "Set the MOONSHOT_API_KEY environment variable or provide an explicit key. "
                    "This backend does not add a default credentials/moonshot_api.txt path."
                )

            resolved_model = resolve_moonshot_model_name(vision_model)
            logger.info(f"creating Kimi / Moonshot-based agent of type: {resolved_model} @ {KIMI_BASE_URL}")
            self.visual_interface = KimiModel(
                api_key=resolved_api_key,
                task=task,
                model=resolved_model,
            )

        elif vision_model in (
            'gemini-pro',
            'gemini-pro-vision',
            'gemini-2.0-flash',
            'gemini-1.5-flash',
            'gemini-1.5-pro',
            'gemini3',
            'gemini-3',
            'gemini3-flash',
            'gemini-3-flash',
            'gemini3-pro',
            'gemini-3-pro',
            'gemini-3-flash-preview',
            'gemini-3-pro-preview',
        ):
            from .gemini import GeminiModel

            # using the gemini key.
            if isinstance(api_key, KeyChain):
                api_key = api_key["gemini"]
            gemini_aliases = {
                'gemini-pro': 'gemini-2.0-flash',
                'gemini-pro-vision': 'gemini-2.0-flash',
                'gemini-1.5-pro': 'gemini-2.0-flash',
                'gemini3': 'gemini-3-flash-preview',
                'gemini-3': 'gemini-3-flash-preview',
                'gemini3-flash': 'gemini-3-flash-preview',
                'gemini-3-flash': 'gemini-3-flash-preview',
                'gemini3-pro': 'gemini-3-pro-preview',
                'gemini-3-pro': 'gemini-3-pro-preview',
            }
            vision_model = gemini_aliases.get(vision_model, vision_model)
            logger.info(f"creating Gemini-based agent of type: {vision_model}")
            self.visual_interface = GeminiModel(api_key=api_key, task=task, model=vision_model)

        elif vision_model in ('qwen', 'qwenllama'):
            from .qwen import QwenModel

            logger.info(f"creating Qwen-based agent of type: Qwen/Qwen2-VL-7B-Instruct.")
            self.visual_interface = QwenModel(task=task)

        elif vision_model in ('phi', 'phillama'):
            from .phi import PhiModel

            logger.info(f"creating Phi-based agent of type: microsoft/Phi-3.5-vision-instruct.")
            self.visual_interface = PhiModel(task=task, model='microsoft/Phi-3.5-vision-instruct')

        elif vision_model == 'llama':
            from .llama import LlamaModel

            logger.info(f"creating LLaMA-based agent of type: meta-llama/Meta-Llama-3.1-8B-Instruct.")
            self.visual_interface = LlamaModel(task=task, model='meta-llama/Meta-Llama-3.1-8B-Instruct')

        elif vision_model in ('minicpm', 'minicpmllama'):
            from .minicpm import MiniCPMModel

            logger.info(f"creating MiniCPM-based agent of type: openbmb/MiniCPM-V-2_6-int4.")
            self.visual_interface = MiniCPMModel(task=task, model='openbmb/MiniCPM-V-2_6-int4')

        elif vision_model in ('intern', 'internllama'):
            from .intern import InternModel

            logger.info(f"creating Intern-based agent of type: OpenGVLab/InternVL2-8B.")
            self.visual_interface = InternModel(task=task, model='OpenGVLab/InternVL2-8B')
        else:
            raise ValueError(f'{vision_model} not matched with any avalable choices.')

        from .cli_backend import CLIBackendModel
        if ((mcp_servers or workspace or backend_options)
                and not isinstance(self.visual_interface, CLIBackendModel)):
            raise ValueError(
                "mcp_servers/workspace/backend_options are only supported by the CLI backends "
                f"(claude-code, agy, codex, kimi-code); {vision_model!r} cannot honor them")




        self._explicit_session_token: str | None = session_token
        self.session_token = session_token if session_token is not None else str(ObjectId())
        self.event_buffer = EventCollection()

    def acp_client(
        self,
        *,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy | None = None,
        mode: str | None = None,
    ) -> ACPBackendDriver:
        """Create an ACP v1 + TaskSolver superset driver for this agent's backend."""
        from .acp import DirectModelACPDriver
        from .cli_backend import CLIBackendModel

        if isinstance(self.visual_interface, CLIBackendModel):
            cli_model = cast(CLIBackendModel, self.visual_interface)
            return cli_model.acp_client(
                handlers=handlers,
                permission_policy=permission_policy,
                mode=mode,
            )
        _ = mode
        return DirectModelACPDriver(
            self.visual_interface,
            model_name=self.vision_model,
            workspace=self.workspace,
            handlers=handlers,
            permission_policy=permission_policy or "allow_once",
        )

    def acp_session(
        self,
        *,
        cwd: str | None = None,
        session_id: str | None = None,
        load: bool = False,
        additional_directories: Sequence[str] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy | None = None,
        mode: str | None = None,
    ) -> TaskSolverACPSession:
        """Open, resume, or load a stateful ACP v1 session bound to this agent's ``TaskSpec``."""
        from .acp import TaskSolverACPSession
        from .cli_backend import CLIBackendModel

        eff_sid = session_id if session_id is not None else self._explicit_session_token
        if isinstance(self.visual_interface, CLIBackendModel):
            cli_model = cast(CLIBackendModel, self.visual_interface)
            wrapped = cli_model.acp_session(
                cwd=cwd,
                session_id=eff_sid,
                load=load,
                additional_directories=additional_directories,
                mcp_servers=mcp_servers,
                handlers=handlers,
                permission_policy=permission_policy,
                mode=mode,
            )
            self.session_token = wrapped.session_id
            return wrapped

        driver = self.acp_client(
            handlers=handlers,
            permission_policy=permission_policy,
            mode=mode,
        )
        target_cwd = cwd or self.workspace
        if eff_sid:
            sess = (
                driver.load_session(
                    eff_sid,
                    target_cwd,
                    additional_directories=additional_directories,
                    mcp_servers=mcp_servers,
                )
                if load
                else driver.resume_session(
                    eff_sid,
                    target_cwd,
                    additional_directories=additional_directories,
                    mcp_servers=mcp_servers,
                )
            )
        else:
            sess = driver.new_session(
                target_cwd,
                additional_directories=additional_directories,
                mcp_servers=mcp_servers,
            )
        sess._owns_driver = True
        wrapped = TaskSolverACPSession.wrap(sess, task=self.task, backend_label=self.vision_model)
        self.session_token = wrapped.session_id
        return wrapped

    def acp_server(
        self,
        *,
        permission_policy: PermissionPolicy | None = None,
        mode: str | None = None,
    ) -> ACPServer:
        """Wrap this agent's backend in a wire-compliant NDJSON ACP v1 server."""
        from wirecap.runtime.acp import ACPServer

        return ACPServer(self.acp_client(permission_policy=permission_policy, mode=mode))

    def list_sessions(
        self,
        *,
        cwd: str | None = None,
        cursor: str | None = None,
    ) -> ListSessionsResponse:
        """List stored ACP sessions for this agent's backend."""
        with self.acp_client() as driver:
            _ = driver.initialize()
            return driver.list_sessions(cwd=cwd or self.workspace, cursor=cursor)

    def fork_session(
        self,
        session_id: str,
        *,
        cwd: str | None = None,
        additional_directories: Sequence[str] = (),
        mcp_servers: MCPServers | Sequence[ACPMcpServer] | None = None,
        handlers: ACPClientHandlers | None = None,
        permission_policy: PermissionPolicy | None = None,
        mode: str | None = None,
    ) -> TaskSolverACPSession:
        """Fork an existing session into a new branch and return a :class:`TaskSolverACPSession`."""
        from .acp import TaskSolverACPSession
        from .cli_backend import CLIBackendModel

        driver = self.acp_client(handlers=handlers, permission_policy=permission_policy, mode=mode)
        _ = driver.initialize()
        forked = driver.fork_session(
            session_id,
            cwd or self.workspace,
            additional_directories=additional_directories,
            mcp_servers=mcp_servers,
        )
        forked._owns_driver = True
        label = (
            cast(CLIBackendModel, self.visual_interface).backend_label
            if isinstance(self.visual_interface, CLIBackendModel)
            else self.vision_model
        )
        wrapped = TaskSolverACPSession.wrap(forked, task=self.task, backend_label=label)
        self.session_token = wrapped.session_id
        return wrapped

    def delete_session(self, session_id: str) -> None:
        """Delete a stored session from this agent's backend."""
        with self.acp_client() as driver:
            _ = driver.initialize()
            driver.delete_session(session_id)

    def save(self, to: str | PathLike[str]) -> Self:
        with open(to, "wb") as f:
            pickle.dump(self, f)
        return self

    @staticmethod
    def load(fp: str | PathLike[str]) -> Agent:
        with open(fp, "rb") as f:
            agent = cast(object, pickle.load(f))
        if not isinstance(agent, Agent):
            raise TypeError("the saved object is not an Agent")
        return agent

    def clear_event_buffer(self) -> None:
        # begins a new session, fresh session id and event_buffer objects.
        self.session_token = str(ObjectId())
        self.event_buffer = EventCollection()

    def think(self, question:Question) -> BackendResult:
        """
        Adds a THINKING event to the event buffer.

        Args:
            question: The question/task instance we seek to solve.
        """

        # make an initial guess if this is going to be the first try
        if len(self.event_buffer.filter_to('ACT')) == 0:
            p_ans, ans, meta, p = self.visual_interface.run_once(question)
        else:
            print('Into think')
            p_ans, ans, meta, p = self.visual_interface.rough_guess(question)

        ev = ThinkEvent(session_token=self.session_token,
                        qa_sequence=[(question, p_ans)])
        self.event_buffer.add_event(ev)

        # update events_collection
        return p_ans, ans, meta, p


    @abstractmethod
    def act(self, p_ans: ParsedAnswer) -> object:
        """
        NEEDS to add an ACTION event to the event buffer.

        Executes the action within the environment, resulting
        in some state change.
        This code is specific to the environment/task that it operates under.
        """
        ...


    @abstractmethod
    def observe(self, state: dict[str, object]) -> object:
        """ Observations
        NEEDS to add an OBSERVE event to the event buffer.

        States are specific to the environment/task that it operates under.
        """
        ...


    def reflect(self) -> Question | None:
        """ Reflections
        Adds a REFLECT event to the event buffer.
        """

        # have we finished the task?

        # evaluator fucntion (self.task.completed) gets the agent itself.
        if self.task.completed is None:
            raise ValueError("this task does not define a completion function")
        evaluation_question, evaluation_answer = cast(AgentCompletion, self.task.completed)(self)
        ev = EvaluateEvent(completion_question=evaluation_question,
                         completion_eval=evaluation_answer)
        # logger.info(f"evaluator says: {evaluation_answer.success()} -- {evaluation_answer}")
        self.event_buffer.add_event(ev)
        if not isinstance(evaluation_answer, CompletionAnswer):
            raise TypeError("an agent evaluation answer must define success()")
        if evaluation_answer.success():
            return None

        # followup func should take in the agent itself,
        # with access to all the events and internal states
        # that it contains, and ask good followup questions
        # to itself.
        if self.followup_func is None:
            raise ValueError("this agent does not define a follow-up function")
        followup = self.followup_func(self)
        ev = FeedbackEvent(feedback=followup)
        self.event_buffer.add_event(ev)
        # otherwise  make the followup.
        return followup

    def interject(self, interjection: InteractEvent) -> Self:
        """ User interjects.
        Adds a INTERACT event to the event buffer

        Main responsibility of method is storage of
        user interactions.
        Composed of:
            1) User actions
            2) State transitions
            3) Reasoning, and/or comments for why the agents
               has failed.
        """
        self.event_buffer.add_event(interjection)
        return self

    def run(self) -> None:
        """ An interface to run the T/A/O/R/I loops
        T = think
        A = act
        O = observe
        R = reflect
        I = interaction/interjection

        A usual flow over the different steps might look something
        like: TAORTAORTAORTAORI, with an interjection at the end
        from the user as a way to teach the agent how to do the right
        thing, as well as explanations for why.
        """

        raise NotImplementedError
