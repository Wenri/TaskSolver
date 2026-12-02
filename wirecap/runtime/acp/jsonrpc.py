"""Bidirectional NDJSON JSON-RPC 2.0 transport for ACP clients and servers.

Key concurrency invariants:
1. Notifications arriving on the wire before a JSON-RPC response are delivered in exact
   wire order *before* that response's ``Future`` resolves, so a ``session/prompt`` caller
   never misses trailing ``session/update`` chunks.
2. Inbound JSON-RPC requests (e.g. ``session/request_permission``, ``fs/*``, ``terminal/*``
   during an active ``session/prompt``) are dispatched onto a ThreadPoolExecutor so the
   reader thread never blocks and ``$/cancel_request`` notifications still arrive promptly.
3. Subprocesses run in their own POSIX session/process group (``start_new_session=True``)
   and ``close()`` reaps the entire process group so MCP/shell children never leak.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from typing import IO, Final, Protocol

from ...types import JSONObject, JSONValue, json_loads_object
from .schema import ACPError, ErrorCode

type RequestId = int | str
type InboundRequestHandler = Callable[[str, JSONObject, threading.Event, RequestId], JSONValue]
type InboundNotificationHandler = Callable[[str, JSONObject], None]


class LineReader(Protocol):
    def readline(self) -> str: ...
    def close(self) -> None: ...


class LineWriter(Protocol):
    def write(self, data: str, /) -> int: ...
    def flush(self) -> None: ...
    def close(self) -> None: ...


class JSONRPCPeer:
    """Bidirectional NDJSON JSON-RPC 2.0 peer over text streams."""

    def __init__(
        self,
        reader: LineReader,
        writer: LineWriter,
        *,
        on_request: InboundRequestHandler | None = None,
        on_notification: InboundNotificationHandler | None = None,
        name: str = "acp-jsonrpc",
        max_workers: int = 8,
    ) -> None:
        self._reader = reader
        self._writer = writer
        self._on_request = on_request
        self._on_notification = on_notification
        self._name = name
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._next_id = 0
        self._pending: dict[RequestId, Future[JSONValue]] = {}
        self._inbound_cancels: dict[RequestId, threading.Event] = {}
        self._closed = False
        self._close_error: Exception | None = None
        self._executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix=f"{name}-req")
        self._reader_thread = threading.Thread(target=self._read_loop, name=f"{name}-reader", daemon=True)
        self._started = False

    def start(self) -> None:
        with self._state_lock:
            if self._started:
                return
            self._started = True
        self._reader_thread.start()

    @property
    def closed(self) -> bool:
        return self._closed

    def wait_closed(self, timeout: float | None = None) -> bool:
        if not self._started:
            return True
        self._reader_thread.join(timeout=timeout)
        return not self._reader_thread.is_alive()

    def _send_raw(self, payload: JSONObject) -> None:
        if self._closed:
            raise ACPError(ErrorCode.INTERNAL_ERROR, "ACP connection is closed")
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._write_lock:
            try:
                _ = self._writer.write(encoded)
                self._writer.flush()
            except OSError as exc:
                raise ACPError(ErrorCode.INTERNAL_ERROR, f"ACP write failed: {exc}") from exc

    def notify(self, method: str, params: Mapping[str, JSONValue] | None = None) -> None:
        msg: JSONObject = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = dict(params)
        self._send_raw(msg)

    def cancel_outbound_request(self, request_id: RequestId) -> None:
        try:
            self.notify("$/cancel_request", {"requestId": request_id})
        except ACPError:
            pass

    def request_async(
        self,
        method: str,
        params: Mapping[str, JSONValue] | None = None,
    ) -> tuple[RequestId, Future[JSONValue]]:
        self.start()
        fut: Future[JSONValue] = Future()
        with self._state_lock:
            if self._closed:
                err = self._close_error or ACPError(ErrorCode.INTERNAL_ERROR, "ACP connection is closed")
                fut.set_exception(err)
                return -1, fut
            self._next_id += 1
            req_id: RequestId = self._next_id
            self._pending[req_id] = fut
        msg: JSONObject = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            msg["params"] = dict(params)
        try:
            self._send_raw(msg)
        except Exception as exc:
            with self._state_lock:
                _ = self._pending.pop(req_id, None)
            if not fut.done():
                fut.set_exception(exc)
        return req_id, fut

    def request(
        self,
        method: str,
        params: Mapping[str, JSONValue] | None = None,
        *,
        timeout: float | None = None,
        cancel_event: threading.Event | None = None,
    ) -> JSONValue:
        req_id, fut = self.request_async(method, params)
        if cancel_event is None:
            try:
                return fut.result(timeout=timeout)
            except TimeoutError as exc:
                self.cancel_outbound_request(req_id)
                with self._state_lock:
                    _ = self._pending.pop(req_id, None)
                raise TimeoutError(f"ACP request {method!r} timed out after {timeout}s") from exc

        # Poll cleanly while watching both `fut` and `cancel_event`.
        done_event = threading.Event()
        fut.add_done_callback(lambda _f: done_event.set())
        sent_cancel = False
        deadline = None if timeout is None else (threading_monotonic() + timeout)
        while not fut.done():
            if cancel_event.is_set() and not sent_cancel:
                sent_cancel = True
                self.cancel_outbound_request(req_id)
            remaining: float | None = None
            if deadline is not None:
                remaining = max(0.0, deadline - threading_monotonic())
                if remaining == 0.0:
                    self.cancel_outbound_request(req_id)
                    with self._state_lock:
                        _ = self._pending.pop(req_id, None)
                    raise TimeoutError(f"ACP request {method!r} timed out after {timeout}s")
            wait_slice = 0.05 if remaining is None else min(0.05, remaining)
            _ = done_event.wait(timeout=wait_slice)
        return fut.result()

    def _read_loop(self) -> None:
        failure: Exception | None = None
        try:
            while not self._closed:
                line = self._reader.readline()
                if not line:
                    break
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    msg = json_loads_object(stripped)
                except ValueError:
                    # Ignore stray non-JSON diagnostic lines or report parse error if needed.
                    continue

                has_method = isinstance(msg.get("method"), str)
                has_id = "id" in msg and msg.get("id") is not None

                if has_method and not has_id:
                    method = str(msg["method"])
                    raw_params = msg.get("params")
                    params: JSONObject = dict(raw_params) if isinstance(raw_params, dict) else {}
                    if method == "$/cancel_request":
                        target_id = params.get("requestId")
                        if isinstance(target_id, (int, str)) and not isinstance(target_id, bool):
                            with self._state_lock:
                                ev = self._inbound_cancels.get(target_id)
                            if ev is not None:
                                ev.set()
                        continue
                    # Deliver notifications synchronously on the reader thread so wire order
                    # relative to subsequent responses is strictly preserved.
                    if self._on_notification is not None:
                        try:
                            self._on_notification(method, params)
                        except Exception:
                            pass
                    continue

                if has_method and has_id:
                    req_id_raw = msg["id"]
                    if not isinstance(req_id_raw, (int, str)) or isinstance(req_id_raw, bool):
                        continue
                    method = str(msg["method"])
                    raw_params = msg.get("params")
                    params = dict(raw_params) if isinstance(raw_params, dict) else {}
                    cancel_ev = threading.Event()
                    with self._state_lock:
                        self._inbound_cancels[req_id_raw] = cancel_ev
                    _ = self._executor.submit(self._handle_inbound_request, req_id_raw, method, params, cancel_ev)
                    continue

                if has_id and not has_method:
                    resp_id = msg["id"]
                    if not isinstance(resp_id, (int, str)) or isinstance(resp_id, bool):
                        continue
                    with self._state_lock:
                        fut = self._pending.pop(resp_id, None)
                    if fut is None or fut.done():
                        continue
                    err_raw = msg.get("error")
                    if isinstance(err_raw, dict):
                        fut.set_exception(ACPError.from_wire(err_raw))
                    else:
                        fut.set_result(msg.get("result"))
        except Exception as exc:
            failure = exc
        finally:
            self._finalize_close(failure or ACPError(ErrorCode.INTERNAL_ERROR, "ACP stream closed"))

    def _handle_inbound_request(
        self,
        req_id: RequestId,
        method: str,
        params: JSONObject,
        cancel_ev: threading.Event,
    ) -> None:
        try:
            if self._on_request is None:
                raise ACPError.method_not_found(method)
            result = self._on_request(method, params, cancel_ev, req_id)
            if cancel_ev.is_set():
                self._send_raw({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": ACPError.request_cancelled().to_wire(),
                })
            else:
                self._send_raw({"jsonrpc": "2.0", "id": req_id, "result": result})
        except ACPError as exc:
            try:
                self._send_raw({"jsonrpc": "2.0", "id": req_id, "error": exc.to_wire()})
            except ACPError:
                pass
        except Exception as exc:
            try:
                err = ACPError(ErrorCode.INTERNAL_ERROR, str(exc))
                self._send_raw({"jsonrpc": "2.0", "id": req_id, "error": err.to_wire()})
            except ACPError:
                pass
        finally:
            with self._state_lock:
                _ = self._inbound_cancels.pop(req_id, None)

    def _finalize_close(self, exc: Exception) -> None:
        with self._state_lock:
            if self._closed:
                return
            self._closed = True
            self._close_error = exc
            pending = list(self._pending.values())
            self._pending.clear()
            for ev in self._inbound_cancels.values():
                ev.set()
            self._inbound_cancels.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def close(self) -> None:
        self._finalize_close(ACPError(ErrorCode.INTERNAL_ERROR, "ACP connection closed"))
        try:
            self._writer.close()
        except Exception:
            pass
        try:
            self._reader.close()
        except Exception:
            pass
        self._executor.shutdown(wait=False, cancel_futures=True)


def threading_monotonic() -> float:
    import time
    return time.monotonic()


class SubprocessJSONRPC:
    """Manages an ACP child process (in its own process group) and its :class:`JSONRPCPeer`."""

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        on_request: InboundRequestHandler | None = None,
        on_notification: InboundNotificationHandler | None = None,
        name: str = "acp-proc",
    ) -> None:
        self.argv: Final = tuple(argv)
        self.cwd: Final = cwd
        proc_env = os.environ.copy()
        if env:
            proc_env.update(env)
        self._proc = subprocess.Popen(
            list(self.argv),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=proc_env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            start_new_session=(os.name == "posix"),
        )
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._stderr_lines: deque[str] = deque(maxlen=300)
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(self._proc.stderr,), daemon=True
        )
        self._stderr_thread.start()
        self.peer: Final = JSONRPCPeer(
            self._proc.stdout,
            self._proc.stdin,
            on_request=on_request,
            on_notification=on_notification,
            name=name,
        )
        self.peer.start()
        self._closed = False
        self._lock = threading.Lock()

    def _drain_stderr(self, stream: IO[str] | None) -> None:
        if stream is None:
            return
        try:
            for line in stream:
                self._stderr_lines.append(line.rstrip("\n"))
        except Exception:
            pass

    @property
    def stderr_tail(self) -> str:
        return "\n".join(self._stderr_lines)

    @property
    def exit_status(self) -> int | None:
        return self._proc.poll()

    def close(self, *, force: bool = False) -> int | None:
        with self._lock:
            if self._closed:
                return self._proc.returncode
            self._closed = True
        if force and os.name == "posix":
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
            _ = self._proc.wait(timeout=1.5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        finally:
            self.peer.close()
            if self._proc.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(self._proc.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    try:
                        _ = self._proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        try:
                            os.killpg(self._proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                else:
                    self._proc.kill()
                try:
                    _ = self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
        return self._proc.returncode
