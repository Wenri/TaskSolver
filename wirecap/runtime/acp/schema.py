"""Agent Client Protocol (ACP v1) typed schema, wire serialization, and conversions.

Matches ``@agentclientprotocol/sdk@1.3.0`` (``PROTOCOL_VERSION = 1``) including all
agent/client methods, all 13 ``session/update`` variants, capability structures,
content blocks, MCP server specs (``stdio``, ``http``, ``sse``, ``acp``), session
config options (``select`` and ``boolean``), permissions, elicitation, filesystem,
and terminal payloads, while preserving ``_meta`` extension payloads throughout.

Parent-side runtime module: stdlib-only, strict BasedPyright compliant (no ``Any``).
"""

from __future__ import annotations

import base64
import mimetypes
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal, cast
from urllib.parse import urlparse, unquote

from ...decode.turns import Usage
from ...types import JSONObject, JSONValue
from ..mcp import MCPServers, env_wrapped_any, normalize_any_server_spec

PROTOCOL_VERSION: Final[int] = 1

AGENT_METHODS: Final[dict[str, str]] = {
    "initialize": "initialize",
    "authenticate": "authenticate",
    "logout": "logout",
    "providers_list": "providers/list",
    "providers_set": "providers/set",
    "providers_disable": "providers/disable",
    "session_new": "session/new",
    "session_load": "session/load",
    "session_list": "session/list",
    "session_delete": "session/delete",
    "session_fork": "session/fork",
    "session_resume": "session/resume",
    "session_close": "session/close",
    "session_set_mode": "session/set_mode",
    "session_set_model": "session/set_model",
    "session_set_config_option": "session/set_config_option",
    "session_prompt": "session/prompt",
    "session_cancel": "session/cancel",
    "mcp_message": "mcp/message",
    "nes_start": "nes/start",
    "nes_suggest": "nes/suggest",
    "nes_accept": "nes/accept",
    "nes_reject": "nes/reject",
    "nes_close": "nes/close",
    "document_did_open": "document/didOpen",
    "document_did_change": "document/didChange",
    "document_did_close": "document/didClose",
    "document_did_save": "document/didSave",
    "document_did_focus": "document/didFocus",
}

CLIENT_METHODS: Final[dict[str, str]] = {
    "session_request_permission": "session/request_permission",
    "session_update": "session/update",
    "fs_write_text_file": "fs/write_text_file",
    "fs_read_text_file": "fs/read_text_file",
    "terminal_create": "terminal/create",
    "terminal_output": "terminal/output",
    "terminal_release": "terminal/release",
    "terminal_wait_for_exit": "terminal/wait_for_exit",
    "terminal_kill": "terminal/kill",
    "mcp_connect": "mcp/connect",
    "mcp_message": "mcp/message",
    "mcp_disconnect": "mcp/disconnect",
    "elicitation_create": "elicitation/create",
    "elicitation_complete": "elicitation/complete",
}

PROTOCOL_METHODS: Final[dict[str, str]] = {
    "cancel_request": "$/cancel_request",
}


class ErrorCode:
    PARSE_ERROR: Final[int] = -32700
    INVALID_REQUEST: Final[int] = -32600
    METHOD_NOT_FOUND: Final[int] = -32601
    INVALID_PARAMS: Final[int] = -32602
    INTERNAL_ERROR: Final[int] = -32603
    REQUEST_CANCELLED: Final[int] = -32800
    AUTH_REQUIRED: Final[int] = -32000
    RESOURCE_NOT_FOUND: Final[int] = -32002


class ACPError(RuntimeError):
    """Structured JSON-RPC / ACP protocol error."""

    def __init__(self, code: int, message: str, data: JSONValue = None) -> None:
        super().__init__(f"ACP error {code}: {message}")
        self.code = code
        self.rpc_message = message
        self.data = data

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"code": self.code, "message": self.rpc_message}
        if self.data is not None:
            out["data"] = self.data
        return out

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ACPError:
        raw_code = obj.get("code")
        code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else ErrorCode.INTERNAL_ERROR
        msg = obj.get("message")
        message = msg if isinstance(msg, str) else "Unknown ACP error"
        return ACPError(code, message, obj.get("data"))

    @staticmethod
    def method_not_found(method: str) -> ACPError:
        return ACPError(ErrorCode.METHOD_NOT_FOUND, f"Method not found: {method}")

    @staticmethod
    def invalid_params(message: str) -> ACPError:
        return ACPError(ErrorCode.INVALID_PARAMS, message)

    @staticmethod
    def auth_required(message: str = "Authentication required") -> ACPError:
        return ACPError(ErrorCode.AUTH_REQUIRED, message)

    @staticmethod
    def resource_not_found(uri: str | None = None) -> ACPError:
        data: JSONObject | None = {"uri": uri} if uri else None
        return ACPError(ErrorCode.RESOURCE_NOT_FOUND, f"Resource not found{f': {uri}' if uri else ''}", data)

    @staticmethod
    def request_cancelled(message: str = "Request cancelled") -> ACPError:
        return ACPError(ErrorCode.REQUEST_CANCELLED, message)


def _opt_str(obj: Mapping[str, JSONValue], key: str) -> str | None:
    val = obj.get(key)
    return val if isinstance(val, str) else None


def _req_str(obj: Mapping[str, JSONValue], key: str, default: str = "") -> str:
    val = obj.get(key)
    return val if isinstance(val, str) else default


def _opt_int(obj: Mapping[str, JSONValue], key: str) -> int | None:
    val = obj.get(key)
    return val if isinstance(val, int) and not isinstance(val, bool) else None


def _opt_bool(obj: Mapping[str, JSONValue], key: str, default: bool = False) -> bool:
    val = obj.get(key)
    return val if isinstance(val, bool) else default


def _opt_meta(obj: Mapping[str, JSONValue]) -> JSONObject | None:
    val = obj.get("_meta")
    return dict(val) if isinstance(val, dict) else None


def _with_meta(out: JSONObject, meta: JSONObject | None) -> JSONObject:
    if meta is not None:
        out["_meta"] = dict(meta)
    return out


# ---- Capabilities & Initialization -------------------------------------------

type PositionEncoding = Literal["utf-16", "utf-32", "utf-8"]
type Role = Literal["assistant", "user"]
type StopReason = Literal["end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"]
type ToolKind = Literal[
    "read", "edit", "delete", "move", "search", "execute", "think", "fetch", "switch_mode", "other"
]
type ToolCallStatus = Literal["pending", "in_progress", "completed", "failed"]
type PermissionOptionKind = Literal["allow_once", "allow_always", "reject_once", "reject_always"]
type PlanPriority = Literal["high", "medium", "low"]
type PlanStatus = Literal["pending", "in_progress", "completed"]


@dataclass(frozen=True)
class Implementation:
    name: str
    version: str
    title: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"name": self.name, "version": self.version}
        if self.title is not None:
            out["title"] = self.title
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> Implementation:
        return Implementation(
            name=_req_str(obj, "name", "unknown"),
            version=_req_str(obj, "version", "0.0.0"),
            title=_opt_str(obj, "title"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class FileSystemCapabilities:
    read_text_file: bool = False
    write_text_file: bool = False

    def to_wire(self) -> JSONObject:
        return {"readTextFile": self.read_text_file, "writeTextFile": self.write_text_file}

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> FileSystemCapabilities:
        if not obj:
            return FileSystemCapabilities()
        return FileSystemCapabilities(
            read_text_file=_opt_bool(obj, "readTextFile"),
            write_text_file=_opt_bool(obj, "writeTextFile"),
        )


@dataclass(frozen=True)
class ElicitationCapabilities:
    form: bool = False
    url: bool = False

    def to_wire(self) -> JSONObject:
        out: JSONObject = {}
        if self.form:
            out["form"] = {}
        if self.url:
            out["url"] = {}
        return out

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> ElicitationCapabilities:
        if not obj:
            return ElicitationCapabilities()
        return ElicitationCapabilities(
            form=obj.get("form") is not None and obj.get("form") is not False,
            url=obj.get("url") is not None and obj.get("url") is not False,
        )


@dataclass(frozen=True)
class ClientCapabilities:
    fs: FileSystemCapabilities = field(default_factory=FileSystemCapabilities)
    terminal: bool = False
    boolean_config_options: bool = True
    plan: bool = True
    terminal_auth: bool = False
    elicitation: ElicitationCapabilities = field(default_factory=ElicitationCapabilities)
    nes: JSONObject | None = None
    position_encodings: tuple[PositionEncoding, ...] | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "fs": self.fs.to_wire(),
            "terminal": self.terminal,
        }
        if self.boolean_config_options:
            out["session"] = {"configOptions": {"boolean": {}}}
        if self.plan:
            out["plan"] = {}
        if self.terminal_auth:
            out["auth"] = {"terminal": True}
        elic = self.elicitation.to_wire()
        if elic:
            out["elicitation"] = elic
        if self.nes is not None:
            out["nes"] = dict(self.nes)
        if self.position_encodings is not None:
            out["positionEncodings"] = list(self.position_encodings)
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> ClientCapabilities:
        if not obj:
            return ClientCapabilities()
        fs_raw = obj.get("fs")
        elic_raw = obj.get("elicitation")
        sess_raw = obj.get("session")
        cfg_raw = sess_raw.get("configOptions") if isinstance(sess_raw, dict) else None
        bool_cfg = (cfg_raw.get("boolean") is not None) if isinstance(cfg_raw, dict) else False
        auth_raw = obj.get("auth")
        term_auth = _opt_bool(auth_raw, "terminal") if isinstance(auth_raw, dict) else False
        nes_raw = obj.get("nes")
        pos_raw = obj.get("positionEncodings")
        encodings: list[PositionEncoding] | None = None
        if isinstance(pos_raw, list):
            encodings = [e for e in pos_raw if e in ("utf-16", "utf-32", "utf-8")]
        return ClientCapabilities(
            fs=FileSystemCapabilities.from_wire(fs_raw if isinstance(fs_raw, dict) else None),
            terminal=_opt_bool(obj, "terminal"),
            boolean_config_options=bool_cfg,
            plan=obj.get("plan") is not None and obj.get("plan") is not False,
            terminal_auth=term_auth,
            elicitation=ElicitationCapabilities.from_wire(elic_raw if isinstance(elic_raw, dict) else None),
            nes=dict(nes_raw) if isinstance(nes_raw, dict) else None,
            position_encodings=tuple(encodings) if encodings is not None else None,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class PromptCapabilities:
    image: bool = False
    audio: bool = False
    embedded_context: bool = False

    def to_wire(self) -> JSONObject:
        return {
            "image": self.image,
            "audio": self.audio,
            "embeddedContext": self.embedded_context,
        }

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> PromptCapabilities:
        if not obj:
            return PromptCapabilities()
        return PromptCapabilities(
            image=_opt_bool(obj, "image"),
            audio=_opt_bool(obj, "audio"),
            embedded_context=_opt_bool(obj, "embeddedContext"),
        )


@dataclass(frozen=True)
class McpCapabilities:
    http: bool = False
    sse: bool = False
    acp: bool = False

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"http": self.http, "sse": self.sse}
        if self.acp:
            out["acp"] = True
        return out

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> McpCapabilities:
        if not obj:
            return McpCapabilities()
        return McpCapabilities(
            http=_opt_bool(obj, "http"),
            sse=_opt_bool(obj, "sse"),
            acp=_opt_bool(obj, "acp"),
        )


@dataclass(frozen=True)
class SessionCapabilities:
    list: bool = False
    resume: bool = False
    close: bool = False
    delete: bool = False
    fork: bool = False
    additional_directories: bool = False

    def to_wire(self) -> JSONObject:
        out: JSONObject = {}
        if self.list:
            out["list"] = {}
        if self.resume:
            out["resume"] = {}
        if self.close:
            out["close"] = {}
        if self.delete:
            out["delete"] = {}
        if self.fork:
            out["fork"] = {}
        if self.additional_directories:
            out["additionalDirectories"] = {}
        return out

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> SessionCapabilities:
        if not obj:
            return SessionCapabilities()
        def _present(key: str) -> bool:
            v = obj.get(key)
            return v is not None and v is not False
        return SessionCapabilities(
            list=_present("list"),
            resume=_present("resume"),
            close=_present("close"),
            delete=_present("delete"),
            fork=_present("fork"),
            additional_directories=_present("additionalDirectories"),
        )


@dataclass(frozen=True)
class AgentCapabilities:
    load_session: bool = False
    prompt_capabilities: PromptCapabilities = field(default_factory=PromptCapabilities)
    mcp_capabilities: McpCapabilities = field(default_factory=McpCapabilities)
    session_capabilities: SessionCapabilities = field(default_factory=SessionCapabilities)
    logout: bool = False
    providers: bool = False
    nes: JSONObject | None = None
    position_encoding: PositionEncoding | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "loadSession": self.load_session,
            "promptCapabilities": self.prompt_capabilities.to_wire(),
            "mcpCapabilities": self.mcp_capabilities.to_wire(),
            "sessionCapabilities": self.session_capabilities.to_wire(),
        }
        if self.logout:
            out["auth"] = {"logout": {}}
        if self.providers:
            out["providers"] = {}
        if self.nes is not None:
            out["nes"] = dict(self.nes)
        if self.position_encoding is not None:
            out["positionEncoding"] = self.position_encoding
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> AgentCapabilities:
        if not obj:
            return AgentCapabilities()
        prompt_raw = obj.get("promptCapabilities")
        mcp_raw = obj.get("mcpCapabilities")
        sess_raw = obj.get("sessionCapabilities") or obj.get("session_capabilities")
        auth_raw = obj.get("auth")
        logout = (auth_raw.get("logout") is not None) if isinstance(auth_raw, dict) else False
        nes_raw = obj.get("nes")
        pos_raw = obj.get("positionEncoding")
        pos: PositionEncoding | None = pos_raw if pos_raw in ("utf-16", "utf-32", "utf-8") else None
        return AgentCapabilities(
            load_session=_opt_bool(obj, "loadSession") or _opt_bool(obj, "load_session"),
            prompt_capabilities=PromptCapabilities.from_wire(prompt_raw if isinstance(prompt_raw, dict) else None),
            mcp_capabilities=McpCapabilities.from_wire(mcp_raw if isinstance(mcp_raw, dict) else None),
            session_capabilities=SessionCapabilities.from_wire(sess_raw if isinstance(sess_raw, dict) else None),
            logout=logout,
            providers=obj.get("providers") is not None and obj.get("providers") is not False,
            nes=dict(nes_raw) if isinstance(nes_raw, dict) else None,
            position_encoding=pos,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class AuthEnvVar:
    name: str
    label: str | None = None
    secret: bool = False
    optional: bool = False

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"name": self.name}
        if self.label is not None:
            out["label"] = self.label
        if self.secret:
            out["secret"] = True
        if self.optional:
            out["optional"] = True
        return out

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> AuthEnvVar:
        return AuthEnvVar(
            name=_req_str(obj, "name"),
            label=_opt_str(obj, "label"),
            secret=_opt_bool(obj, "secret"),
            optional=_opt_bool(obj, "optional"),
        )


@dataclass(frozen=True)
class AuthMethod:
    id: str
    name: str
    description: str | None = None
    type: Literal["agent", "terminal", "env_var"] = "agent"
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    vars: tuple[AuthEnvVar, ...] = ()
    link: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"id": self.id, "name": self.name}
        if self.description is not None:
            out["description"] = self.description
        if self.type == "terminal":
            out["type"] = "terminal"
            if self.args:
                out["args"] = list(self.args)
            if self.env:
                out["env"] = dict(self.env)
        elif self.type == "env_var":
            out["type"] = "env_var"
            out["vars"] = [v.to_wire() for v in self.vars]
            if self.link is not None:
                out["link"] = self.link
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> AuthMethod:
        kind_raw = obj.get("type")
        kind: Literal["agent", "terminal", "env_var"] = (
            kind_raw if kind_raw in ("terminal", "env_var") else "agent"
        )
        raw_args = obj.get("args")
        args = tuple(a for a in raw_args if isinstance(a, str)) if isinstance(raw_args, list) else ()
        raw_env = obj.get("env")
        env = {k: str(v) for k, v in raw_env.items() if isinstance(v, (str, int, float, bool))} if isinstance(raw_env, dict) else {}
        raw_vars = obj.get("vars")
        env_vars = tuple(AuthEnvVar.from_wire(v) for v in raw_vars if isinstance(v, dict)) if isinstance(raw_vars, list) else ()
        return AuthMethod(
            id=_req_str(obj, "id"),
            name=_req_str(obj, "name"),
            description=_opt_str(obj, "description"),
            type=kind,
            args=args,
            env=env,
            vars=env_vars,
            link=_opt_str(obj, "link"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class InitializeRequest:
    protocol_version: int = PROTOCOL_VERSION
    client_capabilities: ClientCapabilities = field(default_factory=ClientCapabilities)
    client_info: Implementation | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "protocolVersion": self.protocol_version,
            "clientCapabilities": self.client_capabilities.to_wire(),
        }
        if self.client_info is not None:
            out["clientInfo"] = self.client_info.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> InitializeRequest:
        caps_raw = obj.get("clientCapabilities")
        info_raw = obj.get("clientInfo")
        return InitializeRequest(
            protocol_version=_opt_int(obj, "protocolVersion") or PROTOCOL_VERSION,
            client_capabilities=ClientCapabilities.from_wire(caps_raw if isinstance(caps_raw, dict) else None),
            client_info=Implementation.from_wire(info_raw) if isinstance(info_raw, dict) else None,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class InitializeResponse:
    protocol_version: int = PROTOCOL_VERSION
    agent_capabilities: AgentCapabilities = field(default_factory=AgentCapabilities)
    auth_methods: tuple[AuthMethod, ...] = ()
    agent_info: Implementation | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "protocolVersion": self.protocol_version,
            "agentCapabilities": self.agent_capabilities.to_wire(),
            "authMethods": [m.to_wire() for m in self.auth_methods],
        }
        if self.agent_info is not None:
            out["agentInfo"] = self.agent_info.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> InitializeResponse:
        caps_raw = obj.get("agentCapabilities")
        auth_raw = obj.get("authMethods")
        info_raw = obj.get("agentInfo")
        methods = tuple(AuthMethod.from_wire(m) for m in auth_raw if isinstance(m, dict)) if isinstance(auth_raw, list) else ()
        return InitializeResponse(
            protocol_version=_opt_int(obj, "protocolVersion") or PROTOCOL_VERSION,
            agent_capabilities=AgentCapabilities.from_wire(caps_raw if isinstance(caps_raw, dict) else None),
            auth_methods=methods,
            agent_info=Implementation.from_wire(info_raw) if isinstance(info_raw, dict) else None,
            meta=_opt_meta(obj),
        )


# ---- Content Blocks ----------------------------------------------------------

@dataclass(frozen=True)
class Annotations:
    audience: tuple[Role, ...] | None = None
    last_modified: str | None = None
    priority: float | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {}
        if self.audience is not None:
            out["audience"] = list(self.audience)
        if self.last_modified is not None:
            out["lastModified"] = self.last_modified
        if self.priority is not None:
            out["priority"] = self.priority
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> Annotations | None:
        if not obj:
            return None
        aud_raw = obj.get("audience")
        aud: tuple[Role, ...] | None = (
            tuple(a for a in aud_raw if a in ("assistant", "user"))
            if isinstance(aud_raw, list) else None
        )
        prio_raw = obj.get("priority")
        prio = float(prio_raw) if isinstance(prio_raw, (int, float)) and not isinstance(prio_raw, bool) else None
        return Annotations(
            audience=aud,
            last_modified=_opt_str(obj, "lastModified"),
            priority=prio,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class TextContent:
    text: str
    annotations: Annotations | None = None
    meta: JSONObject | None = None
    type: Literal["text"] = "text"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "text", "text": self.text}
        if self.annotations is not None:
            out["annotations"] = self.annotations.to_wire()
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class ImageContent:
    data: str
    mime_type: str
    uri: str | None = None
    annotations: Annotations | None = None
    meta: JSONObject | None = None
    type: Literal["image"] = "image"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "image", "data": self.data, "mimeType": self.mime_type}
        if self.uri is not None:
            out["uri"] = self.uri
        if self.annotations is not None:
            out["annotations"] = self.annotations.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_file(path: str | os.PathLike[str], *, mime_type: str | None = None) -> ImageContent:
        resolved = Path(path).resolve()
        raw = resolved.read_bytes()
        guessed = mime_type or _sniff_image_mime(raw) or mimetypes.guess_type(str(resolved))[0] or "image/png"
        return ImageContent(
            data=base64.b64encode(raw).decode("ascii"),
            mime_type=guessed,
            uri=resolved.as_uri(),
        )

    @staticmethod
    def from_data_url(url: str) -> ImageContent:
        header, sep, encoded = url.partition(",")
        if not sep or not header.startswith("data:"):
            raise ValueError("Expected a base64 data URL")
        mime_part = header[len("data:"):].split(";", 1)[0] or "image/png"
        return ImageContent(data=encoded, mime_type=mime_part)

    def to_data_url(self) -> str:
        return f"data:{self.mime_type};base64,{self.data}"


def _sniff_image_mime(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@dataclass(frozen=True)
class AudioContent:
    data: str
    mime_type: str
    annotations: Annotations | None = None
    meta: JSONObject | None = None
    type: Literal["audio"] = "audio"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "audio", "data": self.data, "mimeType": self.mime_type}
        if self.annotations is not None:
            out["annotations"] = self.annotations.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_file(path: str | os.PathLike[str], *, mime_type: str | None = None) -> AudioContent:
        resolved = Path(path).resolve()
        raw = resolved.read_bytes()
        guessed = mime_type or mimetypes.guess_type(str(resolved))[0] or "audio/wav"
        return AudioContent(data=base64.b64encode(raw).decode("ascii"), mime_type=guessed)


@dataclass(frozen=True)
class ResourceLink:
    uri: str
    name: str
    title: str | None = None
    description: str | None = None
    mime_type: str | None = None
    size: int | None = None
    annotations: Annotations | None = None
    meta: JSONObject | None = None
    type: Literal["resource_link"] = "resource_link"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "resource_link", "uri": self.uri, "name": self.name}
        if self.title is not None:
            out["title"] = self.title
        if self.description is not None:
            out["description"] = self.description
        if self.mime_type is not None:
            out["mimeType"] = self.mime_type
        if self.size is not None:
            out["size"] = self.size
        if self.annotations is not None:
            out["annotations"] = self.annotations.to_wire()
        return _with_meta(out, self.meta)

    def file_path(self) -> str | None:
        if self.uri.startswith("file://"):
            parsed = urlparse(self.uri)
            return unquote(parsed.path)
        return None


@dataclass(frozen=True)
class TextResourceContents:
    uri: str
    text: str
    mime_type: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"uri": self.uri, "text": self.text}
        if self.mime_type is not None:
            out["mimeType"] = self.mime_type
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class BlobResourceContents:
    uri: str
    blob: str
    mime_type: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"uri": self.uri, "blob": self.blob}
        if self.mime_type is not None:
            out["mimeType"] = self.mime_type
        return _with_meta(out, self.meta)


type EmbeddedResourcePayload = TextResourceContents | BlobResourceContents


@dataclass(frozen=True)
class EmbeddedResource:
    resource: EmbeddedResourcePayload
    annotations: Annotations | None = None
    meta: JSONObject | None = None
    type: Literal["resource"] = "resource"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "resource", "resource": self.resource.to_wire()}
        if self.annotations is not None:
            out["annotations"] = self.annotations.to_wire()
        return _with_meta(out, self.meta)


type ContentBlock = TextContent | ImageContent | AudioContent | ResourceLink | EmbeddedResource
type PromptInput = str | ContentBlock | Sequence[str | ContentBlock]


def content_block_from_wire(obj: Mapping[str, JSONValue]) -> ContentBlock:
    kind = _req_str(obj, "type", "text")
    ann_raw = obj.get("annotations")
    ann = Annotations.from_wire(ann_raw if isinstance(ann_raw, dict) else None)
    meta = _opt_meta(obj)
    if kind == "text":
        return TextContent(text=_req_str(obj, "text"), annotations=ann, meta=meta)
    if kind == "image":
        return ImageContent(
            data=_req_str(obj, "data"),
            mime_type=_req_str(obj, "mimeType", "image/png"),
            uri=_opt_str(obj, "uri"),
            annotations=ann,
            meta=meta,
        )
    if kind == "audio":
        return AudioContent(
            data=_req_str(obj, "data"),
            mime_type=_req_str(obj, "mimeType", "audio/wav"),
            annotations=ann,
            meta=meta,
        )
    if kind == "resource_link":
        return ResourceLink(
            uri=_req_str(obj, "uri"),
            name=_req_str(obj, "name"),
            title=_opt_str(obj, "title"),
            description=_opt_str(obj, "description"),
            mime_type=_opt_str(obj, "mimeType"),
            size=_opt_int(obj, "size"),
            annotations=ann,
            meta=meta,
        )
    if kind == "resource":
        res_raw = obj.get("resource")
        res_map = res_raw if isinstance(res_raw, dict) else {}
        uri = _req_str(res_map, "uri")
        mime = _opt_str(res_map, "mimeType")
        res_meta = _opt_meta(res_map)
        if "blob" in res_map and isinstance(res_map.get("blob"), str):
            payload: EmbeddedResourcePayload = BlobResourceContents(
                uri=uri, blob=_req_str(res_map, "blob"), mime_type=mime, meta=res_meta
            )
        else:
            payload = TextResourceContents(
                uri=uri, text=_req_str(res_map, "text"), mime_type=mime, meta=res_meta
            )
        return EmbeddedResource(resource=payload, annotations=ann, meta=meta)
    return TextContent(text=_req_str(obj, "text"), annotations=ann, meta=meta)


def normalize_prompt_blocks(prompt: PromptInput) -> list[ContentBlock]:
    if isinstance(prompt, str):
        return [TextContent(text=prompt)]
    if isinstance(prompt, (TextContent, ImageContent, AudioContent, ResourceLink, EmbeddedResource)):
        return [prompt]
    blocks: list[ContentBlock] = []
    for item in prompt:
        if isinstance(item, str):
            blocks.append(TextContent(text=item))
        else:
            blocks.append(item)
    return blocks


def format_block_as_text(block: ContentBlock) -> str:
    """Fallback text rendering for resource/link blocks on backends without native resource blocks."""
    if isinstance(block, TextContent):
        return block.text
    if isinstance(block, ResourceLink):
        path = block.file_path()
        if path:
            return f"[Resource: {block.name} ({path})]"
        return f'<resource_link uri="{block.uri}" name="{block.name}" />'
    if isinstance(block, EmbeddedResource):
        if isinstance(block.resource, TextResourceContents):
            return f'<resource uri="{block.resource.uri}">\n{block.resource.text}\n</resource>'
        return f'<resource uri="{block.resource.uri}" mimeType="{block.resource.mime_type or "application/octet-stream"}" binary="true" />'
    if isinstance(block, ImageContent):
        return f"[Image: {block.uri or block.mime_type}]"
    return f"[Audio: {block.mime_type}]"


# ---- MCP Servers -------------------------------------------------------------

@dataclass(frozen=True)
class EnvVariable:
    name: str
    value: str

    def to_wire(self) -> JSONObject:
        return {"name": self.name, "value": self.value}

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> EnvVariable:
        return EnvVariable(name=_req_str(obj, "name"), value=_req_str(obj, "value"))


@dataclass(frozen=True)
class HttpHeader:
    name: str
    value: str

    def to_wire(self) -> JSONObject:
        return {"name": self.name, "value": self.value}

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> HttpHeader:
        return HttpHeader(name=_req_str(obj, "name"), value=_req_str(obj, "value"))


@dataclass(frozen=True)
class McpServerStdio:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: tuple[EnvVariable, ...] = ()
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        # ACP v1 stdio McpServer deliberately omits `type`.
        out: JSONObject = {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "env": [e.to_wire() for e in self.env],
        }
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class McpServerHttp:
    name: str
    url: str
    headers: tuple[HttpHeader, ...] = ()
    meta: JSONObject | None = None
    type: Literal["http"] = "http"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "type": "http",
            "name": self.name,
            "url": self.url,
            "headers": [h.to_wire() for h in self.headers],
        }
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class McpServerSse:
    name: str
    url: str
    headers: tuple[HttpHeader, ...] = ()
    meta: JSONObject | None = None
    type: Literal["sse"] = "sse"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "type": "sse",
            "name": self.name,
            "url": self.url,
            "headers": [h.to_wire() for h in self.headers],
        }
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class McpServerAcp:
    name: str
    server_id: str
    meta: JSONObject | None = None
    type: Literal["acp"] = "acp"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "acp", "name": self.name, "serverId": self.server_id}
        return _with_meta(out, self.meta)


type ACPMcpServer = McpServerStdio | McpServerHttp | McpServerSse | McpServerAcp


def mcp_server_from_wire(obj: Mapping[str, JSONValue]) -> ACPMcpServer:
    kind = _opt_str(obj, "type")
    name = _req_str(obj, "name")
    meta = _opt_meta(obj)
    if kind == "http":
        raw_h = obj.get("headers")
        headers = tuple(HttpHeader.from_wire(h) for h in raw_h if isinstance(h, dict)) if isinstance(raw_h, list) else ()
        return McpServerHttp(name=name, url=_req_str(obj, "url"), headers=headers, meta=meta)
    if kind == "sse":
        raw_h = obj.get("headers")
        headers = tuple(HttpHeader.from_wire(h) for h in raw_h if isinstance(h, dict)) if isinstance(raw_h, list) else ()
        return McpServerSse(name=name, url=_req_str(obj, "url"), headers=headers, meta=meta)
    if kind == "acp":
        return McpServerAcp(name=name, server_id=_req_str(obj, "serverId"), meta=meta)
    raw_args = obj.get("args")
    args = tuple(a for a in raw_args if isinstance(a, str)) if isinstance(raw_args, list) else ()
    raw_env = obj.get("env")
    env = tuple(EnvVariable.from_wire(e) for e in raw_env if isinstance(e, dict)) if isinstance(raw_env, list) else ()
    return McpServerStdio(name=name, command=_req_str(obj, "command"), args=args, env=env, meta=meta)


def mcp_servers_to_acp(servers: MCPServers | None, *, wrap_pythonhome: bool = True) -> list[ACPMcpServer]:
    if not servers:
        return []
    result: list[ACPMcpServer] = []
    for name, raw_spec in servers.items():
        if raw_spec.get("type") == "sdk":
            # Claude in-process SDK MCP servers are handled directly by ClaudeACPDriver.
            continue
        spec = env_wrapped_any(raw_spec) if (wrap_pythonhome and os.name == "posix") else normalize_any_server_spec(raw_spec)
        spec_map = cast(Mapping[str, object], spec)
        kind = spec_map.get("type")
        if kind == "http":
            headers = tuple(HttpHeader(k, v) for k, v in cast(Mapping[str, str], spec_map["headers"]).items())
            result.append(McpServerHttp(name=name, url=cast(str, spec_map["url"]), headers=headers))
        elif kind == "sse":
            headers = tuple(HttpHeader(k, v) for k, v in cast(Mapping[str, str], spec_map["headers"]).items())
            result.append(McpServerSse(name=name, url=cast(str, spec_map["url"]), headers=headers))
        else:
            env = tuple(EnvVariable(k, v) for k, v in cast(Mapping[str, str], spec_map["env"]).items())
            result.append(
                McpServerStdio(
                    name=name,
                    command=cast(str, spec_map["command"]),
                    args=tuple(cast(list[str], spec_map["args"])),
                    env=env,
                )
            )
    return result


def acp_to_mcp_servers(servers: Sequence[ACPMcpServer]) -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for srv in servers:
        if isinstance(srv, McpServerStdio):
            out[srv.name] = {
                "command": srv.command,
                "args": list(srv.args),
                "env": {e.name: e.value for e in srv.env},
            }
        elif isinstance(srv, McpServerHttp):
            out[srv.name] = {
                "type": "http",
                "url": srv.url,
                "headers": {h.name: h.value for h in srv.headers},
            }
        elif isinstance(srv, McpServerSse):
            out[srv.name] = {
                "type": "sse",
                "url": srv.url,
                "headers": {h.name: h.value for h in srv.headers},
            }
    return out


# ---- Modes, Config Options, Commands, Plans, Tools & Usage -------------------

@dataclass(frozen=True)
class SessionMode:
    id: str
    name: str
    description: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"id": self.id, "name": self.name}
        if self.description is not None:
            out["description"] = self.description
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> SessionMode:
        return SessionMode(
            id=_req_str(obj, "id"),
            name=_req_str(obj, "name"),
            description=_opt_str(obj, "description"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class SessionModeState:
    current_mode_id: str
    available_modes: tuple[SessionMode, ...] = ()
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "currentModeId": self.current_mode_id,
            "availableModes": [m.to_wire() for m in self.available_modes],
        }
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> SessionModeState | None:
        if not obj:
            return None
        modes_raw = obj.get("availableModes")
        modes = tuple(SessionMode.from_wire(m) for m in modes_raw if isinstance(m, dict)) if isinstance(modes_raw, list) else ()
        return SessionModeState(
            current_mode_id=_req_str(obj, "currentModeId", "default"),
            available_modes=modes,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class SessionConfigSelectOption:
    value: str
    name: str
    description: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"value": self.value, "name": self.name}
        if self.description is not None:
            out["description"] = self.description
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> SessionConfigSelectOption:
        return SessionConfigSelectOption(
            value=_req_str(obj, "value"),
            name=_req_str(obj, "name"),
            description=_opt_str(obj, "description"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class SessionConfigSelectGroup:
    group: str
    name: str
    options: tuple[SessionConfigSelectOption, ...] = ()
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "group": self.group,
            "name": self.name,
            "options": [o.to_wire() for o in self.options],
        }
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> SessionConfigSelectGroup:
        raw_opts = obj.get("options")
        opts = tuple(SessionConfigSelectOption.from_wire(o) for o in raw_opts if isinstance(o, dict)) if isinstance(raw_opts, list) else ()
        return SessionConfigSelectGroup(
            group=_req_str(obj, "group"),
            name=_req_str(obj, "name"),
            options=opts,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class SessionConfigSelect:
    id: str
    name: str
    current_value: str
    options: tuple[SessionConfigSelectOption | SessionConfigSelectGroup, ...] = ()
    category: str | None = None
    description: str | None = None
    meta: JSONObject | None = None
    type: Literal["select"] = "select"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "type": "select",
            "id": self.id,
            "name": self.name,
            "currentValue": self.current_value,
            "options": [o.to_wire() for o in self.options],
        }
        if self.category is not None:
            out["category"] = self.category
        if self.description is not None:
            out["description"] = self.description
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class SessionConfigBoolean:
    id: str
    name: str
    current_value: bool
    category: str | None = None
    description: str | None = None
    meta: JSONObject | None = None
    type: Literal["boolean"] = "boolean"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "type": "boolean",
            "id": self.id,
            "name": self.name,
            "currentValue": self.current_value,
        }
        if self.category is not None:
            out["category"] = self.category
        if self.description is not None:
            out["description"] = self.description
        return _with_meta(out, self.meta)


type SessionConfigOption = SessionConfigSelect | SessionConfigBoolean


def config_option_from_wire(obj: Mapping[str, JSONValue]) -> SessionConfigOption:
    kind = _opt_str(obj, "type") or "select"
    if kind == "boolean":
        return SessionConfigBoolean(
            id=_req_str(obj, "id"),
            name=_req_str(obj, "name"),
            current_value=_opt_bool(obj, "currentValue"),
            category=_opt_str(obj, "category"),
            description=_opt_str(obj, "description"),
            meta=_opt_meta(obj),
        )
    raw_opts = obj.get("options")
    opts: list[SessionConfigSelectOption | SessionConfigSelectGroup] = []
    if isinstance(raw_opts, list):
        for item in raw_opts:
            if isinstance(item, dict):
                if "group" in item:
                    opts.append(SessionConfigSelectGroup.from_wire(item))
                else:
                    opts.append(SessionConfigSelectOption.from_wire(item))
    return SessionConfigSelect(
        id=_req_str(obj, "id"),
        name=_req_str(obj, "name"),
        current_value=_req_str(obj, "currentValue"),
        options=tuple(opts),
        category=_opt_str(obj, "category"),
        description=_opt_str(obj, "description"),
        meta=_opt_meta(obj),
    )


@dataclass(frozen=True)
class AvailableCommand:
    name: str
    description: str
    input_hint: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"name": self.name, "description": self.description}
        if self.input_hint is not None:
            out["input"] = {"hint": self.input_hint}
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> AvailableCommand:
        inp = obj.get("input")
        hint = _opt_str(inp, "hint") if isinstance(inp, dict) else None
        return AvailableCommand(
            name=_req_str(obj, "name"),
            description=_req_str(obj, "description"),
            input_hint=hint,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class PlanEntry:
    content: str
    priority: PlanPriority = "medium"
    status: PlanStatus = "pending"
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "content": self.content,
            "priority": self.priority,
            "status": self.status,
        }
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> PlanEntry:
        prio_raw = obj.get("priority")
        prio: PlanPriority = prio_raw if prio_raw in ("high", "medium", "low") else "medium"
        stat_raw = obj.get("status")
        stat: PlanStatus = stat_raw if stat_raw in ("pending", "in_progress", "completed") else "pending"
        return PlanEntry(
            content=_req_str(obj, "content"),
            priority=prio,
            status=stat,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class ToolCallLocation:
    path: str
    line: int | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"path": self.path}
        if self.line is not None:
            out["line"] = self.line
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ToolCallLocation:
        return ToolCallLocation(
            path=_req_str(obj, "path"),
            line=_opt_int(obj, "line"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class ToolCallBlockContent:
    content: ContentBlock
    meta: JSONObject | None = None
    type: Literal["content"] = "content"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "content", "content": self.content.to_wire()}
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class ToolCallDiff:
    path: str
    new_text: str
    old_text: str | None = None
    meta: JSONObject | None = None
    type: Literal["diff"] = "diff"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "diff", "path": self.path, "newText": self.new_text}
        if self.old_text is not None:
            out["oldText"] = self.old_text
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class ToolCallTerminal:
    terminal_id: str
    meta: JSONObject | None = None
    type: Literal["terminal"] = "terminal"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"type": "terminal", "terminalId": self.terminal_id}
        return _with_meta(out, self.meta)


type ToolCallContent = ToolCallBlockContent | ToolCallDiff | ToolCallTerminal


def tool_call_content_from_wire(obj: Mapping[str, JSONValue]) -> ToolCallContent:
    kind = _req_str(obj, "type", "content")
    meta = _opt_meta(obj)
    if kind == "diff":
        return ToolCallDiff(
            path=_req_str(obj, "path"),
            new_text=_req_str(obj, "newText"),
            old_text=_opt_str(obj, "oldText"),
            meta=meta,
        )
    if kind == "terminal":
        return ToolCallTerminal(terminal_id=_req_str(obj, "terminalId"), meta=meta)
    c_raw = obj.get("content")
    block = content_block_from_wire(c_raw) if isinstance(c_raw, dict) else TextContent(text="")
    return ToolCallBlockContent(content=block, meta=meta)


_VALID_TOOL_KINDS: Final = frozenset({
    "read", "edit", "delete", "move", "search", "execute", "think", "fetch", "switch_mode", "other"
})
_VALID_TOOL_STATUSES: Final = frozenset({"pending", "in_progress", "completed", "failed"})


@dataclass
class ToolCall:
    tool_call_id: str
    title: str
    name: str | None = None
    kind: ToolKind | None = None
    status: ToolCallStatus | None = None
    content: list[ToolCallContent] = field(default_factory=list)
    locations: list[ToolCallLocation] = field(default_factory=list)
    raw_input: JSONValue = None
    raw_output: JSONValue = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"toolCallId": self.tool_call_id, "title": self.title}
        if self.name is not None:
            out["name"] = self.name
        if self.kind is not None:
            out["kind"] = self.kind
        if self.status is not None:
            out["status"] = self.status
        if self.content:
            out["content"] = [c.to_wire() for c in self.content]
        if self.locations:
            out["locations"] = [loc.to_wire() for loc in self.locations]
        if self.raw_input is not None:
            out["rawInput"] = self.raw_input
        if self.raw_output is not None:
            out["rawOutput"] = self.raw_output
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ToolCall:
        kind_raw = obj.get("kind")
        kind = cast(ToolKind, kind_raw) if isinstance(kind_raw, str) and kind_raw in _VALID_TOOL_KINDS else None
        status_raw = obj.get("status")
        status = cast(ToolCallStatus, status_raw) if isinstance(status_raw, str) and status_raw in _VALID_TOOL_STATUSES else None
        raw_content = obj.get("content")
        content = [tool_call_content_from_wire(c) for c in raw_content if isinstance(c, dict)] if isinstance(raw_content, list) else []
        raw_locs = obj.get("locations")
        locs = [ToolCallLocation.from_wire(loc) for loc in raw_locs if isinstance(loc, dict)] if isinstance(raw_locs, list) else []
        return ToolCall(
            tool_call_id=_req_str(obj, "toolCallId"),
            title=_req_str(obj, "title"),
            name=_opt_str(obj, "name"),
            kind=kind,
            status=status,
            content=content,
            locations=locs,
            raw_input=obj.get("rawInput"),
            raw_output=obj.get("rawOutput"),
            meta=_opt_meta(obj),
        )

    def apply_update(self, update: ToolCallUpdate) -> None:
        if update.title is not None:
            self.title = update.title
        if update.name is not None:
            self.name = update.name
        if update.kind is not None:
            self.kind = update.kind
        if update.status is not None:
            self.status = update.status
        if update.content is not None:
            self.content = list(update.content)
        if update.locations is not None:
            self.locations = list(update.locations)
        if update.raw_input is not None:
            self.raw_input = update.raw_input
        if update.raw_output is not None:
            self.raw_output = update.raw_output


@dataclass(frozen=True)
class ToolCallUpdate:
    tool_call_id: str
    title: str | None = None
    name: str | None = None
    kind: ToolKind | None = None
    status: ToolCallStatus | None = None
    content: tuple[ToolCallContent, ...] | None = None
    locations: tuple[ToolCallLocation, ...] | None = None
    raw_input: JSONValue = None
    raw_output: JSONValue = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"toolCallId": self.tool_call_id}
        if self.title is not None:
            out["title"] = self.title
        if self.name is not None:
            out["name"] = self.name
        if self.kind is not None:
            out["kind"] = self.kind
        if self.status is not None:
            out["status"] = self.status
        if self.content is not None:
            out["content"] = [c.to_wire() for c in self.content]
        if self.locations is not None:
            out["locations"] = [loc.to_wire() for loc in self.locations]
        if self.raw_input is not None:
            out["rawInput"] = self.raw_input
        if self.raw_output is not None:
            out["rawOutput"] = self.raw_output
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ToolCallUpdate:
        kind_raw = obj.get("kind")
        kind = cast(ToolKind, kind_raw) if isinstance(kind_raw, str) and kind_raw in _VALID_TOOL_KINDS else None
        status_raw = obj.get("status")
        status = cast(ToolCallStatus, status_raw) if isinstance(status_raw, str) and status_raw in _VALID_TOOL_STATUSES else None
        raw_content = obj.get("content")
        content = (
            tuple(tool_call_content_from_wire(c) for c in raw_content if isinstance(c, dict))
            if isinstance(raw_content, list) else None
        )
        raw_locs = obj.get("locations")
        locs = (
            tuple(ToolCallLocation.from_wire(loc) for loc in raw_locs if isinstance(loc, dict))
            if isinstance(raw_locs, list) else None
        )
        return ToolCallUpdate(
            tool_call_id=_req_str(obj, "toolCallId"),
            title=_opt_str(obj, "title"),
            name=_opt_str(obj, "name"),
            kind=kind,
            status=status,
            content=content,
            locations=locs,
            raw_input=obj.get("rawInput"),
            raw_output=obj.get("rawOutput"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class Cost:
    amount: float
    currency: str = "USD"

    def to_wire(self) -> JSONObject:
        return {"amount": self.amount, "currency": self.currency}

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> Cost | None:
        if not obj:
            return None
        amt = obj.get("amount")
        if not isinstance(amt, (int, float)) or isinstance(amt, bool):
            return None
        return Cost(amount=float(amt), currency=_req_str(obj, "currency", "USD"))


@dataclass(frozen=True)
class ACPUsage:
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int | None = None
    cached_read_tokens: int | None = None
    cached_write_tokens: int | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "totalTokens": self.total_tokens,
            "inputTokens": self.input_tokens,
            "outputTokens": self.output_tokens,
        }
        if self.thought_tokens is not None:
            out["thoughtTokens"] = self.thought_tokens
        if self.cached_read_tokens is not None:
            out["cachedReadTokens"] = self.cached_read_tokens
        if self.cached_write_tokens is not None:
            out["cachedWriteTokens"] = self.cached_write_tokens
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> ACPUsage | None:
        if not obj:
            return None
        inp = _opt_int(obj, "inputTokens") or 0
        out = _opt_int(obj, "outputTokens") or 0
        tot = _opt_int(obj, "totalTokens")
        if tot is None:
            tot = inp + out
        return ACPUsage(
            total_tokens=tot,
            input_tokens=inp,
            output_tokens=out,
            thought_tokens=_opt_int(obj, "thoughtTokens"),
            cached_read_tokens=_opt_int(obj, "cachedReadTokens"),
            cached_write_tokens=_opt_int(obj, "cachedWriteTokens"),
            meta=_opt_meta(obj),
        )

    @staticmethod
    def from_wirecap_usage(u: Usage) -> ACPUsage:
        return ACPUsage(
            total_tokens=u.total_tokens or (u.input_tokens + u.output_tokens),
            input_tokens=u.input_tokens,
            output_tokens=u.output_tokens,
            thought_tokens=u.reasoning_output_tokens or None,
            cached_read_tokens=u.cached_input_tokens or None,
        )

    def to_wirecap_usage(self) -> Usage:
        return Usage(
            input_tokens=self.input_tokens,
            cached_input_tokens=self.cached_read_tokens or 0,
            output_tokens=self.output_tokens,
            reasoning_output_tokens=self.thought_tokens or 0,
            total_tokens=self.total_tokens,
            raw=self.to_wire(),
        )


# ---- All 13 `session/update` Variants ----------------------------------------

@dataclass(frozen=True)
class UserMessageChunk:
    content: ContentBlock
    message_id: str | None = None
    meta: JSONObject | None = None
    session_update: Literal["user_message_chunk"] = "user_message_chunk"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "user_message_chunk", "content": self.content.to_wire()}
        if self.message_id is not None:
            out["messageId"] = self.message_id
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class AgentMessageChunk:
    content: ContentBlock
    message_id: str | None = None
    meta: JSONObject | None = None
    session_update: Literal["agent_message_chunk"] = "agent_message_chunk"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "agent_message_chunk", "content": self.content.to_wire()}
        if self.message_id is not None:
            out["messageId"] = self.message_id
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class AgentThoughtChunk:
    content: ContentBlock
    message_id: str | None = None
    meta: JSONObject | None = None
    session_update: Literal["agent_thought_chunk"] = "agent_thought_chunk"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "agent_thought_chunk", "content": self.content.to_wire()}
        if self.message_id is not None:
            out["messageId"] = self.message_id
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class ToolCallStart:
    tool_call: ToolCall
    session_update: Literal["tool_call"] = "tool_call"

    def to_wire(self) -> JSONObject:
        out = self.tool_call.to_wire()
        out["sessionUpdate"] = "tool_call"
        return out


@dataclass(frozen=True)
class ToolCallProgress:
    tool_call_update: ToolCallUpdate
    session_update: Literal["tool_call_update"] = "tool_call_update"

    def to_wire(self) -> JSONObject:
        out = self.tool_call_update.to_wire()
        out["sessionUpdate"] = "tool_call_update"
        return out


@dataclass(frozen=True)
class PlanSnapshot:
    entries: tuple[PlanEntry, ...]
    meta: JSONObject | None = None
    session_update: Literal["plan"] = "plan"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "plan", "entries": [e.to_wire() for e in self.entries]}
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class PlanStructuredUpdate:
    plan: JSONObject
    meta: JSONObject | None = None
    session_update: Literal["plan_update"] = "plan_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "plan_update", "plan": dict(self.plan)}
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class PlanRemovedUpdate:
    plan_id: str
    meta: JSONObject | None = None
    session_update: Literal["plan_removed"] = "plan_removed"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "plan_removed", "planId": self.plan_id}
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class AvailableCommandsUpdate:
    available_commands: tuple[AvailableCommand, ...]
    meta: JSONObject | None = None
    session_update: Literal["available_commands_update"] = "available_commands_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "sessionUpdate": "available_commands_update",
            "availableCommands": [c.to_wire() for c in self.available_commands],
        }
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class CurrentModeUpdate:
    current_mode_id: str
    meta: JSONObject | None = None
    session_update: Literal["current_mode_update"] = "current_mode_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "current_mode_update", "currentModeId": self.current_mode_id}
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class ConfigOptionUpdate:
    config_options: tuple[SessionConfigOption, ...]
    meta: JSONObject | None = None
    session_update: Literal["config_option_update"] = "config_option_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "sessionUpdate": "config_option_update",
            "configOptions": [o.to_wire() for o in self.config_options],
        }
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class SessionInfoUpdate:
    title: str | None = None
    updated_at: str | None = None
    meta: JSONObject | None = None
    session_update: Literal["session_info_update"] = "session_info_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "session_info_update"}
        if self.title is not None:
            out["title"] = self.title
        if self.updated_at is not None:
            out["updatedAt"] = self.updated_at
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class UsageUpdate:
    used: int
    size: int
    cost: Cost | None = None
    meta: JSONObject | None = None
    session_update: Literal["usage_update"] = "usage_update"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionUpdate": "usage_update", "used": self.used, "size": self.size}
        if self.cost is not None:
            out["cost"] = self.cost.to_wire()
        return _with_meta(out, self.meta)


@dataclass(frozen=True)
class CustomSessionUpdate:
    session_update: str
    payload: JSONObject

    def to_wire(self) -> JSONObject:
        return {"sessionUpdate": self.session_update, **self.payload}


type SessionUpdate = (
    UserMessageChunk
    | AgentMessageChunk
    | AgentThoughtChunk
    | ToolCallStart
    | ToolCallProgress
    | PlanSnapshot
    | PlanStructuredUpdate
    | PlanRemovedUpdate
    | AvailableCommandsUpdate
    | CurrentModeUpdate
    | ConfigOptionUpdate
    | SessionInfoUpdate
    | UsageUpdate
    | CustomSessionUpdate
)


def session_update_from_wire(obj: Mapping[str, JSONValue]) -> SessionUpdate:
    kind = _req_str(obj, "sessionUpdate")
    meta = _opt_meta(obj)
    if kind in ("user_message_chunk", "agent_message_chunk", "agent_thought_chunk"):
        c_raw = obj.get("content")
        block = content_block_from_wire(c_raw) if isinstance(c_raw, dict) else TextContent(text="")
        msg_id = _opt_str(obj, "messageId")
        if kind == "user_message_chunk":
            return UserMessageChunk(content=block, message_id=msg_id, meta=meta)
        if kind == "agent_thought_chunk":
            return AgentThoughtChunk(content=block, message_id=msg_id, meta=meta)
        return AgentMessageChunk(content=block, message_id=msg_id, meta=meta)
    if kind == "tool_call":
        return ToolCallStart(tool_call=ToolCall.from_wire(obj))
    if kind == "tool_call_update":
        return ToolCallProgress(tool_call_update=ToolCallUpdate.from_wire(obj))
    if kind == "plan":
        raw_entries = obj.get("entries")
        entries = tuple(PlanEntry.from_wire(e) for e in raw_entries if isinstance(e, dict)) if isinstance(raw_entries, list) else ()
        return PlanSnapshot(entries=entries, meta=meta)
    if kind == "plan_update":
        plan_raw = obj.get("plan")
        return PlanStructuredUpdate(plan=dict(plan_raw) if isinstance(plan_raw, dict) else {}, meta=meta)
    if kind == "plan_removed":
        return PlanRemovedUpdate(plan_id=_req_str(obj, "planId"), meta=meta)
    if kind == "available_commands_update":
        raw_cmds = obj.get("availableCommands")
        cmds = tuple(AvailableCommand.from_wire(c) for c in raw_cmds if isinstance(c, dict)) if isinstance(raw_cmds, list) else ()
        return AvailableCommandsUpdate(available_commands=cmds, meta=meta)
    if kind == "current_mode_update":
        return CurrentModeUpdate(current_mode_id=_req_str(obj, "currentModeId"), meta=meta)
    if kind == "config_option_update":
        raw_opts = obj.get("configOptions")
        opts = tuple(config_option_from_wire(o) for o in raw_opts if isinstance(o, dict)) if isinstance(raw_opts, list) else ()
        return ConfigOptionUpdate(config_options=opts, meta=meta)
    if kind == "session_info_update":
        return SessionInfoUpdate(title=_opt_str(obj, "title"), updated_at=_opt_str(obj, "updatedAt"), meta=meta)
    if kind == "usage_update":
        cost_raw = obj.get("cost")
        return UsageUpdate(
            used=_opt_int(obj, "used") or 0,
            size=_opt_int(obj, "size") or 0,
            cost=Cost.from_wire(cost_raw if isinstance(cost_raw, dict) else None),
            meta=meta,
        )
    rest = {k: v for k, v in obj.items() if k != "sessionUpdate"}
    return CustomSessionUpdate(session_update=kind, payload=rest)


@dataclass(frozen=True)
class SessionNotification:
    session_id: str
    update: SessionUpdate
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionId": self.session_id, "update": self.update.to_wire()}
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> SessionNotification:
        upd_raw = obj.get("update")
        upd = session_update_from_wire(upd_raw) if isinstance(upd_raw, dict) else CustomSessionUpdate("unknown", {})
        return SessionNotification(
            session_id=_req_str(obj, "sessionId"),
            update=upd,
            meta=_opt_meta(obj),
        )


# ---- Session Lifecycle & Prompt Payloads -------------------------------------

@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    cwd: str
    additional_directories: tuple[str, ...] = ()
    title: str | None = None
    updated_at: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessionId": self.session_id, "cwd": self.cwd}
        if self.additional_directories:
            out["additionalDirectories"] = list(self.additional_directories)
        if self.title is not None:
            out["title"] = self.title
        if self.updated_at is not None:
            out["updatedAt"] = self.updated_at
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> SessionInfo:
        raw_dirs = obj.get("additionalDirectories")
        dirs = tuple(d for d in raw_dirs if isinstance(d, str)) if isinstance(raw_dirs, list) else ()
        return SessionInfo(
            session_id=_req_str(obj, "sessionId"),
            cwd=_req_str(obj, "cwd"),
            additional_directories=dirs,
            title=_opt_str(obj, "title"),
            updated_at=_opt_str(obj, "updatedAt"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class SessionSetupState:
    session_id: str
    modes: SessionModeState | None = None
    config_options: tuple[SessionConfigOption, ...] = ()
    meta: JSONObject | None = None

    def to_wire(self, *, include_session_id: bool = True) -> JSONObject:
        out: JSONObject = {}
        if include_session_id:
            out["sessionId"] = self.session_id
        if self.modes is not None:
            out["modes"] = self.modes.to_wire()
        if self.config_options:
            out["configOptions"] = [o.to_wire() for o in self.config_options]
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None, *, fallback_session_id: str = "") -> SessionSetupState:
        if not obj:
            return SessionSetupState(session_id=fallback_session_id)
        modes_raw = obj.get("modes")
        opts_raw = obj.get("configOptions")
        opts = tuple(config_option_from_wire(o) for o in opts_raw if isinstance(o, dict)) if isinstance(opts_raw, list) else ()
        return SessionSetupState(
            session_id=_req_str(obj, "sessionId", fallback_session_id),
            modes=SessionModeState.from_wire(modes_raw if isinstance(modes_raw, dict) else None),
            config_options=opts,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class ListSessionsResponse:
    sessions: tuple[SessionInfo, ...] = ()
    next_cursor: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"sessions": [s.to_wire() for s in self.sessions]}
        if self.next_cursor is not None:
            out["nextCursor"] = self.next_cursor
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ListSessionsResponse:
        raw = obj.get("sessions")
        sessions = tuple(SessionInfo.from_wire(s) for s in raw if isinstance(s, dict)) if isinstance(raw, list) else ()
        return ListSessionsResponse(
            sessions=sessions,
            next_cursor=_opt_str(obj, "nextCursor"),
            meta=_opt_meta(obj),
        )


_VALID_STOP_REASONS: Final = frozenset({
    "end_turn", "max_tokens", "max_turn_requests", "refusal", "cancelled"
})


@dataclass(frozen=True)
class PromptResponse:
    stop_reason: StopReason = "end_turn"
    usage: ACPUsage | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"stopReason": self.stop_reason}
        if self.usage is not None:
            out["usage"] = self.usage.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> PromptResponse:
        sr_raw = obj.get("stopReason")
        sr: StopReason = cast(StopReason, sr_raw) if isinstance(sr_raw, str) and sr_raw in _VALID_STOP_REASONS else "end_turn"
        usage_raw = obj.get("usage")
        return PromptResponse(
            stop_reason=sr,
            usage=ACPUsage.from_wire(usage_raw if isinstance(usage_raw, dict) else None),
            meta=_opt_meta(obj),
        )


# ---- Client Reverse-RPC Payloads (Permissions, Elicitation, FS, Terminal) ----

@dataclass(frozen=True)
class PermissionOption:
    option_id: str
    name: str
    kind: PermissionOptionKind
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"optionId": self.option_id, "name": self.name, "kind": self.kind}
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> PermissionOption:
        kind_raw = obj.get("kind")
        kind: PermissionOptionKind = (
            kind_raw if kind_raw in ("allow_once", "allow_always", "reject_once", "reject_always")
            else "allow_once"
        )
        return PermissionOption(
            option_id=_req_str(obj, "optionId"),
            name=_req_str(obj, "name"),
            kind=kind,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class PermissionCancelled:
    outcome: Literal["cancelled"] = "cancelled"

    def to_wire(self) -> JSONObject:
        return {"outcome": "cancelled"}


@dataclass(frozen=True)
class PermissionSelected:
    option_id: str
    meta: JSONObject | None = None
    outcome: Literal["selected"] = "selected"

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"outcome": "selected", "optionId": self.option_id}
        return _with_meta(out, self.meta)


type PermissionOutcome = PermissionCancelled | PermissionSelected


@dataclass(frozen=True)
class RequestPermissionRequest:
    session_id: str
    tool_call: ToolCallUpdate
    options: tuple[PermissionOption, ...]
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {
            "sessionId": self.session_id,
            "toolCall": self.tool_call.to_wire(),
            "options": [o.to_wire() for o in self.options],
        }
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> RequestPermissionRequest:
        tc_raw = obj.get("toolCall")
        tc = ToolCallUpdate.from_wire(tc_raw) if isinstance(tc_raw, dict) else ToolCallUpdate(tool_call_id="")
        raw_opts = obj.get("options")
        opts = tuple(PermissionOption.from_wire(o) for o in raw_opts if isinstance(o, dict)) if isinstance(raw_opts, list) else ()
        return RequestPermissionRequest(
            session_id=_req_str(obj, "sessionId"),
            tool_call=tc,
            options=opts,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class RequestPermissionResponse:
    outcome: PermissionOutcome
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"outcome": self.outcome.to_wire()}
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> RequestPermissionResponse:
        out_raw = obj.get("outcome")
        if isinstance(out_raw, dict) and out_raw.get("outcome") == "selected":
            outcome: PermissionOutcome = PermissionSelected(
                option_id=_req_str(out_raw, "optionId"),
                meta=_opt_meta(out_raw),
            )
        else:
            outcome = PermissionCancelled()
        return RequestPermissionResponse(outcome=outcome, meta=_opt_meta(obj))


@dataclass(frozen=True)
class ElicitationRequest:
    mode: Literal["form", "url"]
    message: str
    session_id: str | None = None
    tool_call_id: str | None = None
    request_id: str | int | None = None
    requested_schema: JSONObject | None = None
    elicitation_id: str | None = None
    url: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"mode": self.mode, "message": self.message}
        if self.session_id is not None:
            out["sessionId"] = self.session_id
        if self.tool_call_id is not None:
            out["toolCallId"] = self.tool_call_id
        if self.request_id is not None:
            out["requestId"] = self.request_id
        if self.mode == "form" and self.requested_schema is not None:
            out["requestedSchema"] = dict(self.requested_schema)
        if self.mode == "url":
            if self.elicitation_id is not None:
                out["elicitationId"] = self.elicitation_id
            if self.url is not None:
                out["url"] = self.url
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ElicitationRequest:
        mode_raw = obj.get("mode")
        mode: Literal["form", "url"] = "url" if mode_raw == "url" else "form"
        req_id_raw = obj.get("requestId")
        req_id = req_id_raw if isinstance(req_id_raw, (str, int)) and not isinstance(req_id_raw, bool) else None
        schema_raw = obj.get("requestedSchema")
        return ElicitationRequest(
            mode=mode,
            message=_req_str(obj, "message"),
            session_id=_opt_str(obj, "sessionId"),
            tool_call_id=_opt_str(obj, "toolCallId"),
            request_id=req_id,
            requested_schema=dict(schema_raw) if isinstance(schema_raw, dict) else None,
            elicitation_id=_opt_str(obj, "elicitationId"),
            url=_opt_str(obj, "url"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class ElicitationResponse:
    action: Literal["accept", "decline", "cancel"]
    content: JSONObject | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"action": self.action}
        if self.action == "accept" and self.content is not None:
            out["content"] = dict(self.content)
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> ElicitationResponse:
        act_raw = obj.get("action")
        action: Literal["accept", "decline", "cancel"] = (
            act_raw if act_raw in ("accept", "decline", "cancel") else "decline"
        )
        content_raw = obj.get("content")
        return ElicitationResponse(
            action=action,
            content=dict(content_raw) if isinstance(content_raw, dict) else None,
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class TerminalExitStatus:
    exit_code: int | None = None
    signal: str | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {}
        if self.exit_code is not None:
            out["exitCode"] = self.exit_code
        if self.signal is not None:
            out["signal"] = self.signal
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue] | None) -> TerminalExitStatus | None:
        if not obj:
            return None
        return TerminalExitStatus(
            exit_code=_opt_int(obj, "exitCode"),
            signal=_opt_str(obj, "signal"),
            meta=_opt_meta(obj),
        )


@dataclass(frozen=True)
class TerminalOutputResponse:
    output: str
    truncated: bool = False
    exit_status: TerminalExitStatus | None = None
    meta: JSONObject | None = None

    def to_wire(self) -> JSONObject:
        out: JSONObject = {"output": self.output, "truncated": self.truncated}
        if self.exit_status is not None:
            out["exitStatus"] = self.exit_status.to_wire()
        return _with_meta(out, self.meta)

    @staticmethod
    def from_wire(obj: Mapping[str, JSONValue]) -> TerminalOutputResponse:
        es_raw = obj.get("exitStatus")
        return TerminalOutputResponse(
            output=_req_str(obj, "output"),
            truncated=_opt_bool(obj, "truncated"),
            exit_status=TerminalExitStatus.from_wire(es_raw if isinstance(es_raw, dict) else None),
            meta=_opt_meta(obj),
        )
