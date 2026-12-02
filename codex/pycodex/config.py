"""MCP server registration for codex — the pycodex counterpart of pyagy.config.

codex takes its MCP servers as ``-c mcp_servers.<name>=<inline TOML>`` config
flags; the rendering lives in ``wirecap.runtime.mcp``. The policy applied here
mirrors :func:`pyagy.config.normalize_server_spec`: the launcher exports
``PYTHONHOME`` for codex's embedded interpreter, codex hands its environment to
every MCP server it spawns, and that silently breaks servers that start a
different Python (``uv run``'s venv interpreter) — so by default every server
command is wrapped ``/usr/bin/env -u PYTHONHOME …`` (idempotent).
"""

from wirecap.runtime.mcp import MCPServers, codex_config_flags, env_wrapped_any, normalize_any_server_spec


def mcp_flags(servers: MCPServers, unset_pythonhome: bool = True) -> list[str]:
    """``-c mcp_servers.<name>=<TOML>`` flags for arbitrary stdio or remote HTTP/SSE
    MCP specs, PYTHONHOME-unwrapped by default (see module docstring).
    Server names must be bare TOML keys — enforced by the renderer."""
    normalized = {name: (env_wrapped_any(spec) if unset_pythonhome
                         else normalize_any_server_spec(spec))
                  for name, spec in servers.items()}
    return codex_config_flags(normalized)
