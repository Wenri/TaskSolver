"""pykimi — a provider wrapper for Moonshot's Kimi Code CLI, sibling to pycodex/pyagy.

Runs the vendored, wiretap-patched kimi-code (a Node CLI) with the wirecap bridge loaded
in-process: a small N-API addon (``kimi/native/wirecap_node.cc``) embeds CPython exactly like
codex's compiled-in bridge, and the vendored source carries a three-line patch that emits every
model request (``kimi_request``), every streamed model event (``kimi_event``) and every persisted
wire-journal record (``kimi_wire``) into it. The embedded worker decodes them into ``kimi_turn``s
written to the ``WIRE_CAPTURE`` JSONL (authoritative) and streamed home over the same mp-child
channel agy and codex use.

Public API:
    pykimi.ask("What is 2+2?")   -> KimiResponse (.text / .model / .usage / .request / .turns)
    pykimi.ask_many(prompt, n)   -> [KimiResponse, ...]
    pykimi.Session(...)          -> multi-turn shell-mode session (WireSession base)
    pykimi.resume(session_id)    -> Session resuming a stored session (kimi -S <id>)
    pykimi.continue_latest()     -> Session resuming the workdir's newest (kimi --continue)
    pykimi.KimiCodeModel(...)    -> a TaskSolver-contract backend (pulls tasksolver — lazy)

Exports are LAZY (PEP 562): importing ``pykimi.kimi_process`` (the WIRE_MODULE the embedded
interpreter loads) runs this package __init__, which must stay import-pure — so ``client`` (and
especially ``model``, which imports ``tasksolver``) are imported only on attribute access, never
at package load. The in-process decode side is ``pykimi.kimi_process``.
"""

from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from wirecap.runtime.workspace import ensure_git_workspace as ensure_git_workspace
    from .acp import ACPClient as ACPClient, KimiACPDriver as KimiACPDriver
    from .client import (KimiResponse as KimiResponse, Session as Session, Usage as Usage,
                         ask as ask, ask_many as ask_many, continue_latest as continue_latest,
                         resume as resume)
    from .config import (encode_workdir_key as encode_workdir_key, kimi_mcp_toml_lines as kimi_mcp_toml_lines,
                         mcp_json as mcp_json, trust_workspace as trust_workspace)
    from .model import KimiCodeModel as KimiCodeModel
    from .sessions import (find_session_dir as find_session_dir, latest_session_id as latest_session_id,
                           list_sessions as list_sessions, read_transcript as read_transcript,
                           read_wire as read_wire)

_LAZY = {
    "ACPClient": ".acp",
    "KimiACPDriver": ".acp",
    "ask": ".client",
    "ask_many": ".client",
    "KimiResponse": ".client",
    "Usage": ".client",
    # multi-turn shell-mode sessions on the shared WireSession base
    "Session": ".client",
    "resume": ".client",
    "continue_latest": ".client",
    "KimiCodeModel": ".model",
    # re-exported so callers can seed a workspace before ask() — same name as pyagy/pycodex.
    "ensure_git_workspace": "wirecap.runtime.workspace",
    # kimi-code's native session store (read-only), the pycodex.sessions counterpart
    "latest_session_id": ".sessions",
    "list_sessions": ".sessions",
    "find_session_dir": ".sessions",
    "read_wire": ".sessions",
    "read_transcript": ".sessions",
    # MCP server registration + workspace-trust seeding (the pycodex.config counterpart)
    "mcp_json": ".config",
    "kimi_mcp_toml_lines": ".config",
    "trust_workspace": ".config",
    "encode_workdir_key": ".config",
}


def __getattr__(name: str) -> object:
    mod = _LAZY.get(name)
    if mod is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    return cast(object, getattr(importlib.import_module(mod, __name__), name))


def __dir__() -> list[str]:
    return sorted(_LAZY)


__all__ = ['ACPClient', 'KimiACPDriver', 'KimiCodeModel', 'KimiResponse', 'Session', 'Usage', 'ask', 'ask_many', 'continue_latest', 'encode_workdir_key', 'ensure_git_workspace', 'find_session_dir', 'kimi_mcp_toml_lines', 'latest_session_id', 'list_sessions', 'mcp_json', 'read_transcript', 'read_wire', 'resume', 'trust_workspace']   # so `from pykimi import *` binds the lazy names
