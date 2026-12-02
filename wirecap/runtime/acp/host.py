"""Client-side ACP host capabilities: permissions, elicitation, filesystem, and terminals.

Provides both customizable handler protocols and spec-compliant local host defaults:
- :func:`resolve_permission`: maps policy literals (``"allow_once"``, ``"allow_always"``,
  ``"reject_once"``, ``"reject_always"``, ``"cancel"``) or a Python callback to a valid
  :class:`RequestPermissionResponse`, honouring active turn cancellation.
- :class:`LocalFileSystemHandler`: implements ``fs/read_text_file`` (1-based line + limit
  slicing) and ``fs/write_text_file`` with optional root-directory confinement.
- :class:`LocalTerminalManager`: implements ``terminal/create``, ``terminal/output``,
  ``terminal/wait_for_exit``, ``terminal/kill``, and ``terminal/release`` with process-group
  reaping and UTF-8 character-boundary front truncation at ``outputByteLimit``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from ...types import JSONObject, JSONValue
from .schema import (
    ACPError,
    ClientCapabilities,
    ElicitationCapabilities,
    ElicitationRequest,
    ElicitationResponse,
    EnvVariable,
    FileSystemCapabilities,
    PermissionCancelled,
    PermissionOption,
    PermissionOptionKind,
    PermissionOutcome,
    PermissionSelected,
    RequestPermissionRequest,
    RequestPermissionResponse,
    SessionNotification,
    TerminalExitStatus,
    TerminalOutputResponse,
)

type PermissionDecision = PermissionOutcome | RequestPermissionResponse | str | bool
type PermissionCallback = Callable[[RequestPermissionRequest], PermissionDecision]
type PermissionPolicy = (
    Literal["allow_once", "allow_always", "reject_once", "reject_always", "cancel"]
    | PermissionCallback
)
type ElicitationCallback = Callable[[ElicitationRequest], ElicitationResponse]
type UpdateCallback = Callable[[SessionNotification], None]
type ExtRequestCallback = Callable[[str, JSONObject], JSONObject]
type ExtNotificationCallback = Callable[[str, JSONObject], None]


def _select_by_preference(
    options: Sequence[PermissionOption],
    preferred_kinds: Sequence[PermissionOptionKind],
) -> PermissionOutcome:
    for kind in preferred_kinds:
        for opt in options:
            if opt.kind == kind:
                return PermissionSelected(option_id=opt.option_id)
    if options:
        return PermissionSelected(option_id=options[0].option_id)
    return PermissionCancelled()


def resolve_permission(
    request: RequestPermissionRequest,
    policy: PermissionPolicy = "allow_once",
    *,
    cancelled: threading.Event | None = None,
) -> RequestPermissionResponse:
    """Evaluate ``policy`` against ``request``; if ``cancelled`` is set, return ``cancelled``."""
    if cancelled is not None and cancelled.is_set():
        return RequestPermissionResponse(outcome=PermissionCancelled())

    if callable(policy):
        raw = policy(request)
        if cancelled is not None and cancelled.is_set():
            return RequestPermissionResponse(outcome=PermissionCancelled())
        if isinstance(raw, RequestPermissionResponse):
            return raw
        if isinstance(raw, (PermissionCancelled, PermissionSelected)):
            return RequestPermissionResponse(outcome=raw)
        if isinstance(raw, bool):
            return RequestPermissionResponse(
                outcome=_select_by_preference(
                    request.options,
                    ("allow_once", "allow_always") if raw else ("reject_once", "reject_always"),
                )
            )
        # String: either an exact option_id or a PermissionOptionKind name
        if raw == "cancel":
            return RequestPermissionResponse(outcome=PermissionCancelled())
        for opt in request.options:
            if opt.option_id == raw:
                return RequestPermissionResponse(outcome=PermissionSelected(option_id=opt.option_id))
        if raw in ("allow_once", "allow_always", "reject_once", "reject_always"):
            return RequestPermissionResponse(outcome=_select_by_preference(request.options, (raw,)))
        raise ValueError(f"Unknown permission decision {raw!r}")

    if policy == "cancel":
        return RequestPermissionResponse(outcome=PermissionCancelled())
    if policy == "allow_always":
        return RequestPermissionResponse(
            outcome=_select_by_preference(request.options, ("allow_always", "allow_once"))
        )
    if policy == "allow_once":
        return RequestPermissionResponse(
            outcome=_select_by_preference(request.options, ("allow_once", "allow_always"))
        )
    if policy == "reject_always":
        return RequestPermissionResponse(
            outcome=_select_by_preference(request.options, ("reject_always", "reject_once"))
        )
    return RequestPermissionResponse(
        outcome=_select_by_preference(request.options, ("reject_once", "reject_always"))
    )


class FileSystemHandler(Protocol):
    def read_text_file(
        self, session_id: str, path: str, *, line: int | None = None, limit: int | None = None
    ) -> str: ...
    def write_text_file(self, session_id: str, path: str, content: str) -> None: ...


class LocalFileSystemHandler:
    """Spec-compliant local ``fs/read_text_file`` and ``fs/write_text_file`` handler.

    ``path`` must be absolute per ACP v1. When ``allowed_roots`` is non-empty,
    access outside those resolved directories raises ``ACPError.invalid_params``.
    """

    def __init__(
        self,
        *,
        allowed_roots: Sequence[str | os.PathLike[str]] | None = None,
        allow_write: bool = True,
    ) -> None:
        self._roots = tuple(Path(r).resolve() for r in allowed_roots) if allowed_roots else ()
        self.allow_write = allow_write

    def _check_path(self, raw_path: str, *, write: bool = False) -> Path:
        if not os.path.isabs(raw_path):
            raise ACPError.invalid_params(f"ACP file path must be absolute: {raw_path!r}")
        if write and not self.allow_write:
            raise ACPError.method_not_found("fs/write_text_file")
        resolved = Path(raw_path).resolve()
        if self._roots and not any(resolved == root or root in resolved.parents for root in self._roots):
            raise ACPError.invalid_params(f"Path {raw_path!r} is outside allowed workspace roots")
        return resolved

    def read_text_file(
        self, session_id: str, path: str, *, line: int | None = None, limit: int | None = None
    ) -> str:
        _ = session_id
        target = self._check_path(path, write=False)
        if not target.exists():
            raise ACPError.resource_not_found(target.as_uri())
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise ACPError(-32603, f"Failed to read {path}: {exc}") from exc
        if line is None and limit is None:
            return text
        lines = text.splitlines(keepends=True)
        start = max(0, (line - 1) if (line is not None and line >= 1) else 0)
        end = (start + limit) if (limit is not None and limit >= 0) else len(lines)
        return "".join(lines[start:end])

    def write_text_file(self, session_id: str, path: str, content: str) -> None:
        _ = session_id
        target = self._check_path(path, write=True)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_text(content, encoding="utf-8")
        except OSError as exc:
            raise ACPError(-32603, f"Failed to write {path}: {exc}") from exc


class TerminalHandler(Protocol):
    def create(
        self,
        session_id: str,
        command: str,
        *,
        args: Sequence[str] = (),
        env: Sequence[EnvVariable] = (),
        cwd: str | None = None,
        output_byte_limit: int | None = None,
    ) -> str: ...
    def output(self, session_id: str, terminal_id: str) -> TerminalOutputResponse: ...
    def wait_for_exit(self, session_id: str, terminal_id: str) -> TerminalExitStatus: ...
    def kill(self, session_id: str, terminal_id: str) -> None: ...
    def release(self, session_id: str, terminal_id: str) -> None: ...
    def close_all(self) -> None: ...


def utf8_tail_truncate(data: bytes, limit: int | None) -> tuple[str, bool]:
    """Keep at most the trailing ``limit`` bytes of ``data``, advancing to a valid UTF-8 start."""
    if limit is None or len(data) <= limit:
        return data.decode("utf-8", errors="replace"), False
    if limit <= 0:
        return "", len(data) > 0
    sliced = data[-limit:]
    # Skip leading UTF-8 continuation bytes (0b10xxxxxx) so we split cleanly on a codepoint boundary.
    idx = 0
    while idx < len(sliced) and idx < 4 and (sliced[idx] & 0xC0) == 0x80:
        idx += 1
    return sliced[idx:].decode("utf-8", errors="replace"), True


class _ManagedProcess:
    def __init__(
        self,
        session_id: str,
        proc: subprocess.Popen[bytes],
        output_byte_limit: int | None,
    ) -> None:
        self.session_id = session_id
        self.proc = proc
        self.output_byte_limit = output_byte_limit
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._truncated = False
        self._done = threading.Event()
        self._exit_status: TerminalExitStatus | None = None
        self._reader = threading.Thread(target=self._drain, daemon=True)
        self._reader.start()

    def _drain(self) -> None:
        stdout = self.proc.stdout
        if stdout is not None:
            fd = stdout.fileno()
            while True:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                with self._lock:
                    self._buf.extend(chunk)
                    if self.output_byte_limit is not None and len(self._buf) > self.output_byte_limit:
                        self._truncated = True
                        if self.output_byte_limit <= 0:
                            self._buf.clear()
                        else:
                            del self._buf[:-self.output_byte_limit]
            stdout.close()
        rc = self.proc.wait()
        sig_name: str | None = None
        exit_code: int | None = rc
        if rc < 0:
            exit_code = None
            try:
                sig_name = signal.Signals(-rc).name
            except ValueError:
                sig_name = f"SIG{-rc}"
        with self._lock:
            self._exit_status = TerminalExitStatus(exit_code=exit_code, signal=sig_name)
        self._done.set()

    def snapshot(self) -> TerminalOutputResponse:
        with self._lock:
            raw = bytes(self._buf)
            already_truncated = self._truncated
            status = self._exit_status
        text, tail_trunc = utf8_tail_truncate(raw, self.output_byte_limit)
        return TerminalOutputResponse(
            output=text,
            truncated=already_truncated or tail_trunc,
            exit_status=status,
        )

    def wait_exit(self, timeout: float | None = None) -> TerminalExitStatus:
        _ = self._done.wait(timeout=timeout)
        with self._lock:
            return self._exit_status or TerminalExitStatus()

    def kill(self) -> None:
        if self.proc.poll() is not None:
            return
        if os.name == "posix":
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                return
            try:
                _ = self.proc.wait(timeout=1.0)
                return
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        else:
            self.proc.kill()
        try:
            _ = self.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


class LocalTerminalManager:
    """Spec-compliant local ``terminal/*`` process manager."""

    def __init__(self, *, default_output_byte_limit: int = 4 * 1024 * 1024) -> None:
        self._default_limit = default_output_byte_limit
        self._lock = threading.Lock()
        self._procs: dict[str, _ManagedProcess] = {}

    def _get(self, terminal_id: str) -> _ManagedProcess:
        with self._lock:
            entry = self._procs.get(terminal_id)
        if entry is None:
            raise ACPError.resource_not_found(f"terminal://{terminal_id}")
        return entry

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
        proc_env = os.environ.copy()
        proc_env.pop("PYTHONHOME", None)
        for item in env:
            proc_env[item.name] = item.value
        argv = [command, *args] if args else (["/bin/sh", "-c", command] if (" " in command and not os.path.isfile(command)) else [command])
        try:
            proc = subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                cwd=cwd,
                env=proc_env,
                start_new_session=(os.name == "posix"),
            )
        except OSError as exc:
            raise ACPError(-32603, f"Failed to launch terminal command {command!r}: {exc}") from exc
        term_id = f"term_{uuid.uuid4().hex[:12]}"
        limit = self._default_limit if output_byte_limit is None else output_byte_limit
        managed = _ManagedProcess(session_id, proc, limit)
        with self._lock:
            self._procs[term_id] = managed
        return term_id

    def output(self, session_id: str, terminal_id: str) -> TerminalOutputResponse:
        _ = session_id
        return self._get(terminal_id).snapshot()

    def wait_for_exit(self, session_id: str, terminal_id: str) -> TerminalExitStatus:
        _ = session_id
        return self._get(terminal_id).wait_exit()

    def kill(self, session_id: str, terminal_id: str) -> None:
        _ = session_id
        self._get(terminal_id).kill()

    def release(self, session_id: str, terminal_id: str) -> None:
        _ = session_id
        with self._lock:
            entry = self._procs.pop(terminal_id, None)
        if entry is not None:
            entry.kill()
            _ = entry.wait_exit(timeout=2.0)

    def release_session(self, session_id: str) -> None:
        with self._lock:
            ids = [tid for tid, entry in self._procs.items() if entry.session_id == session_id]
        for tid in ids:
            self.release(session_id, tid)

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._procs.values())
            self._procs.clear()
        for entry in entries:
            entry.kill()
            _ = entry.wait_exit(timeout=2.0)


@dataclass
class ACPClientHandlers:
    """Bundle of client-side handlers and policies exposed to an ACP agent."""

    on_update: UpdateCallback | None = None
    permission_policy: PermissionPolicy = "allow_once"
    elicitation_handler: ElicitationCallback | None = None
    fs_handler: FileSystemHandler | None = None
    terminal_handler: TerminalHandler | None = None
    ext_request_handler: ExtRequestCallback | None = None
    ext_notification_handler: ExtNotificationCallback | None = None
    enable_plan_updates: bool = True
    enable_boolean_config: bool = True
    enable_terminal_auth: bool = False

    @staticmethod
    def local_defaults(
        *,
        workspace: str | os.PathLike[str] | None = None,
        allow_write: bool = True,
        enable_terminal: bool = True,
        permission_policy: PermissionPolicy = "allow_once",
        on_update: UpdateCallback | None = None,
        elicitation_handler: ElicitationCallback | None = None,
    ) -> ACPClientHandlers:
        roots = [workspace] if workspace is not None else None
        return ACPClientHandlers(
            on_update=on_update,
            permission_policy=permission_policy,
            elicitation_handler=elicitation_handler,
            fs_handler=LocalFileSystemHandler(allowed_roots=roots, allow_write=allow_write),
            terminal_handler=LocalTerminalManager() if enable_terminal else None,
        )

    def capabilities(self) -> ClientCapabilities:
        has_fs = self.fs_handler is not None
        allow_write = getattr(self.fs_handler, "allow_write", True) if has_fs else False
        has_elic = self.elicitation_handler is not None
        return ClientCapabilities(
            fs=FileSystemCapabilities(
                read_text_file=has_fs,
                write_text_file=bool(has_fs and allow_write),
            ),
            terminal=self.terminal_handler is not None,
            boolean_config_options=self.enable_boolean_config,
            plan=self.enable_plan_updates,
            terminal_auth=self.enable_terminal_auth,
            elicitation=ElicitationCapabilities(form=has_elic, url=has_elic),
        )

    def dispatch_request(
        self,
        method: str,
        params: Mapping[str, JSONValue],
        *,
        cancelled: threading.Event | None = None,
    ) -> JSONObject:
        if method == "session/request_permission":
            req = RequestPermissionRequest.from_wire(params)
            return resolve_permission(req, self.permission_policy, cancelled=cancelled).to_wire()

        if method == "fs/read_text_file":
            if self.fs_handler is None:
                raise ACPError.method_not_found(method)
            sid = str(params.get("sessionId") or "")
            path = params.get("path")
            if not isinstance(path, str) or not path:
                raise ACPError.invalid_params("fs/read_text_file requires 'path'")
            line_raw = params.get("line")
            limit_raw = params.get("limit")
            line = line_raw if isinstance(line_raw, int) and not isinstance(line_raw, bool) else None
            limit = limit_raw if isinstance(limit_raw, int) and not isinstance(limit_raw, bool) else None
            content = self.fs_handler.read_text_file(sid, path, line=line, limit=limit)
            return {"content": content}

        if method == "fs/write_text_file":
            if self.fs_handler is None:
                raise ACPError.method_not_found(method)
            sid = str(params.get("sessionId") or "")
            path = params.get("path")
            content = params.get("content")
            if not isinstance(path, str) or not path or not isinstance(content, str):
                raise ACPError.invalid_params("fs/write_text_file requires string 'path' and 'content'")
            self.fs_handler.write_text_file(sid, path, content)
            return {}

        if method.startswith("terminal/"):
            if self.terminal_handler is None:
                raise ACPError.method_not_found(method)
            sid = str(params.get("sessionId") or "")
            if method == "terminal/create":
                cmd = params.get("command")
                if not isinstance(cmd, str) or not cmd:
                    raise ACPError.invalid_params("terminal/create requires 'command'")
                raw_args = params.get("args")
                args = [a for a in raw_args if isinstance(a, str)] if isinstance(raw_args, list) else []
                raw_env = params.get("env")
                env = [EnvVariable.from_wire(e) for e in raw_env if isinstance(e, dict)] if isinstance(raw_env, list) else []
                cwd_raw = params.get("cwd")
                cwd = cwd_raw if isinstance(cwd_raw, str) and cwd_raw else None
                lim_raw = params.get("outputByteLimit")
                lim = lim_raw if isinstance(lim_raw, int) and not isinstance(lim_raw, bool) else None
                tid = self.terminal_handler.create(sid, cmd, args=args, env=env, cwd=cwd, output_byte_limit=lim)
                return {"terminalId": tid}
            tid_raw = params.get("terminalId")
            if not isinstance(tid_raw, str) or not tid_raw:
                raise ACPError.invalid_params(f"{method} requires 'terminalId'")
            if method == "terminal/output":
                return self.terminal_handler.output(sid, tid_raw).to_wire()
            if method == "terminal/wait_for_exit":
                return self.terminal_handler.wait_for_exit(sid, tid_raw).to_wire()
            if method == "terminal/kill":
                self.terminal_handler.kill(sid, tid_raw)
                return {}
            if method == "terminal/release":
                self.terminal_handler.release(sid, tid_raw)
                return {}

        if method == "elicitation/create":
            if self.elicitation_handler is None:
                return ElicitationResponse(action="decline").to_wire()
            elic_req = ElicitationRequest.from_wire(params)
            return self.elicitation_handler(elic_req).to_wire()

        if self.ext_request_handler is not None:
            return self.ext_request_handler(method, dict(params))

        raise ACPError.method_not_found(method)

    def dispatch_notification(self, method: str, params: Mapping[str, JSONValue]) -> None:
        if method == "session/update":
            if self.on_update is not None:
                self.on_update(SessionNotification.from_wire(params))
            return
        if self.ext_notification_handler is not None:
            self.ext_notification_handler(method, dict(params))

    def close(self) -> None:
        if self.terminal_handler is not None:
            self.terminal_handler.close_all()
