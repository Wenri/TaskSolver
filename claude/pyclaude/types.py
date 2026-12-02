"""Typed boundaries for the lazily loaded Claude SDK."""
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from os import PathLike
from typing import Literal, Protocol, runtime_checkable
from typing_extensions import TypedDict

from wirecap.types import JSONObject, JSONValue


type Prompt = str | list[JSONObject]
type Tools = str | list[str] | tuple[str, ...] | None
type MCPServers = Mapping[str, Mapping[str, object]]


class AskOptions(TypedDict, total=False, closed=True):
    model: str | None
    workspace: str | PathLike[str] | None
    timeout: float | None
    api_key: str | None
    extra_env: dict[str, str] | None
    mcp_servers: MCPServers | None
    session_id: str | None
    tools: Tools
    allowed_tools: Tools
    permission_mode: str
    sdk_options: dict[str, object] | None


@runtime_checkable
class SDKSystemMessage(Protocol):
    subtype: str
    data: JSONObject


@runtime_checkable
class SDKAssistantMessage(Protocol):
    parent_tool_use_id: str | None
    model: str
    content: Sequence[object]


@runtime_checkable
class SDKUserMessage(Protocol):
    content: str | Sequence[object]
    parent_tool_use_id: str | None


@runtime_checkable
class SDKResultMessage(Protocol):
    session_id: str
    usage: JSONObject | None
    total_cost_usd: float | None
    result: str | None
    is_error: bool
    subtype: str


@runtime_checkable
class SDKStreamEvent(Protocol):
    uuid: str
    session_id: str
    event: Mapping[str, JSONValue]
    parent_tool_use_id: str | None


@runtime_checkable
class SDKTextBlock(Protocol):
    text: str


@runtime_checkable
class SDKThinkingBlock(Protocol):
    thinking: str


@runtime_checkable
class SDKToolUseBlock(Protocol):
    id: str
    name: str
    input: Mapping[str, JSONValue]


@runtime_checkable
class SDKServerToolUseBlock(Protocol):
    id: str
    name: str
    input: Mapping[str, JSONValue]


@runtime_checkable
class SDKToolResultBlock(Protocol):
    tool_use_id: str
    content: str | Sequence[Mapping[str, JSONValue]] | None
    is_error: bool | None


class SDKToolPermissionContext(Protocol):
    tool_use_id: str | None
    title: str | None
    display_name: str | None
    description: str | None
    decision_reason: str | None
    blocked_path: str | None


class SDKSessionInfoProtocol(Protocol):
    session_id: str
    summary: str
    last_modified: int
    file_size: int | None
    custom_title: str | None
    first_prompt: str | None
    git_branch: str | None
    cwd: str | None
    tag: str | None
    created_at: int | None


class SDKSessionMessageProtocol(Protocol):
    type: Literal["user", "assistant"]
    uuid: str
    session_id: str
    message: object


class SDKForkSessionResultProtocol(Protocol):
    session_id: str


class SDKClient(Protocol):
    async def query(self, prompt: str | AsyncIterator[JSONObject]) -> None: ...
    def receive_response(self) -> AsyncIterator[object]: ...


class ACPSDKClient(Protocol):
    async def query(self, prompt: str | AsyncIterator[JSONObject], session_id: str = "default") -> None: ...
    def receive_response(self) -> AsyncIterator[object]: ...
    def receive_messages(self) -> AsyncIterator[object]: ...
    async def interrupt(self) -> None: ...
    async def set_permission_mode(self, mode: str) -> None: ...
    async def set_model(self, model: str | None = None) -> None: ...
    async def get_server_info(self) -> JSONObject | None: ...


class TerminalSDKClient(Protocol):
    async def query(self, prompt: str) -> None: ...
    def receive_response(self) -> AsyncIterator[object]: ...
    async def interrupt(self) -> None: ...
    async def get_server_info(self) -> JSONObject | None: ...


class SDKOptionsFactory[OptionsT](Protocol):
    def ClaudeAgentOptions(self, **options: object) -> OptionsT: ...


class TerminalSDK(SDKOptionsFactory[object], Protocol):
    def ClaudeSDKClient(self, *, options: object,
                        transport: object) -> AbstractAsyncContextManager[TerminalSDKClient]: ...


class SDK(SDKOptionsFactory[object], Protocol):
    SystemMessage: type[SDKSystemMessage]
    AssistantMessage: type[SDKAssistantMessage]
    ResultMessage: type[SDKResultMessage]
    TextBlock: type[SDKTextBlock]
    ThinkingBlock: type[SDKThinkingBlock]
    def ClaudeSDKClient(self, *, options: object) -> AbstractAsyncContextManager[SDKClient]: ...


class ACPSDK(SDKOptionsFactory[object], Protocol):
    __version__: str
    SystemMessage: type[SDKSystemMessage]
    AssistantMessage: type[SDKAssistantMessage]
    UserMessage: type[SDKUserMessage]
    ResultMessage: type[SDKResultMessage]
    StreamEvent: type[SDKStreamEvent]
    TextBlock: type[SDKTextBlock]
    ThinkingBlock: type[SDKThinkingBlock]
    ToolUseBlock: type[SDKToolUseBlock]
    ToolResultBlock: type[SDKToolResultBlock]
    PermissionResultAllow: Callable[..., object]
    PermissionResultDeny: Callable[..., object]
    def ClaudeSDKClient(self, *, options: object) -> AbstractAsyncContextManager[ACPSDKClient]: ...
    def list_sessions(
        self,
        directory: str | None = None,
        limit: int | None = None,
        offset: int = 0,
        include_worktrees: bool = True,
    ) -> list[SDKSessionInfoProtocol]: ...
    def get_session_messages(
        self,
        session_id: str,
        directory: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[SDKSessionMessageProtocol]: ...
    def fork_session(
        self,
        session_id: str,
        directory: str | None = None,
        up_to_message_id: str | None = None,
        title: str | None = None,
    ) -> SDKForkSessionResultProtocol: ...
    def delete_session(self, session_id: str, directory: str | None = None) -> None: ...
