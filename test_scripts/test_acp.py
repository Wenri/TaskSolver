#!/usr/bin/env python3
"""Comprehensive offline tests for TaskSolver's ACP v1 + strict-superset interface.

Covers:
  1. ACP v1 wire schema round-trips (all 13 SessionUpdate variants, ContentBlocks, MCP servers,
     capabilities, config options, permissions, elicitation, usage).
  2. Host capabilities: LocalFileSystemHandler (1-based line slicing & root confinement) and
     LocalTerminalManager (UTF-8 multi-byte tail truncation & process-group reaping).
  3. Full stdio subprocess wire round-trip (SubprocessACPDriver <-> ACPServer) including
     bidirectional mid-turn fs/*, terminal/*, session/request_permission, elicitation/create,
     session/load replay, session/fork, session/cancel, and _tasksolver/* superset extensions.
  4. Live bundled binary ACP v1 handshakes for KimiACPDriver (`kimi acp`) and AgyACPDriver
     (`agy acp`) with zero network calls.
  5. ClaudeACPDriver (single-task persistent actor, StreamEvent deltas, can_use_tool, interrupt,
     session store ops), CodexACPDriver (app-server notifications, approvals, steer, interrupt),
     DirectModelACPDriver, Question <-> ACP ContentBlocks, and Agent.acp_session().run_once()
     with TaskSpec parse retries.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
import tempfile
import textwrap
import time
from types import SimpleNamespace
from typing import Final, Literal, cast
import unittest
from unittest.mock import patch

_ROOT: Final = Path(__file__).resolve().parents[1]
sys.path[:0] = [
    str(_ROOT / "antigravity"),
    str(_ROOT / "claude"),
    str(_ROOT / "claude" / "vendor" / "sdk" / "src"),
    str(_ROOT / "codex"),
    str(_ROOT / "codex" / "vendor" / "sdk" / "python" / "src"),
    str(_ROOT / "kimi"),
    str(_ROOT),
]

from PIL import Image

from tasksolver.acp import (
    ACPClientHandlers,
    ACPError,
    ACPMcpServer,
    ACPUsage,
    AgentMessageChunk,
    AgentThoughtChunk,
    AudioContent,
    AvailableCommand,
    AvailableCommandsUpdate,
    BlobResourceContents,
    ConfigOptionUpdate,
    ContentBlock,
    Cost,
    CurrentModeUpdate,
    CustomSessionUpdate,
    ElicitationRequest,
    ElicitationResponse,
    EmbeddedResource,
    EnvVariable,
    HttpHeader,
    ImageContent,
    LocalFileSystemHandler,
    LocalTerminalManager,
    McpServerAcp,
    McpServerHttp,
    McpServerSse,
    McpServerStdio,
    PermissionSelected,
    PlanEntry,
    PlanRemovedUpdate,
    PlanSnapshot,
    PlanStructuredUpdate,
    RequestPermissionRequest,
    RequestPermissionResponse,
    ResourceLink,
    SessionConfigBoolean,
    SessionConfigSelect,
    SessionConfigSelectGroup,
    SessionConfigSelectOption,
    SessionInfoUpdate,
    SessionUpdate,
    SubprocessACPDriver,
    TaskSolverACPSession,
    TextContent,
    TextResourceContents,
    ToolCall,
    ToolCallBlockContent,
    ToolCallDiff,
    ToolCallLocation,
    ToolCallProgress,
    ToolCallStart,
    ToolCallTerminal,
    ToolCallUpdate,
    UsageUpdate,
    UserMessageChunk,
    acp_to_mcp_servers,
    config_option_from_wire,
    content_block_from_wire,
    mcp_server_from_wire,
    mcp_servers_to_acp,
    session_update_from_wire,
    utf8_tail_truncate,
)
from tasksolver.agent import Agent
from tasksolver.common import ParsedAnswer, Question, TaskSpec
from tasksolver.exceptions import GPTMaxTriesExceededException, GPTOutputParseException
from wirecap.decode.turns import Usage
from wirecap.runtime import mcp as runtime_mcp
from wirecap.types import JSONObject, JSONValue


class IntAnswer(ParsedAnswer):
    def __init__(self, value: int) -> None:
        super().__init__()
        self.value = value

    @staticmethod
    def parser(gpt_raw: str) -> IntAnswer:
        try:
            return IntAnswer(int(gpt_raw.strip()))
        except ValueError as exc:
            raise GPTOutputParseException(f"Expected integer, got {gpt_raw!r}") from exc

    def __str__(self) -> str:
        return str(self.value)


def make_int_task() -> TaskSpec:
    return TaskSpec(
        name="int_task",
        description="Return only an integer.",
        answer_type=IntAnswer,
        followup_func=None,
        completed_func=None,
    )


# ---------------------------------------------------------------------------
# 1. Schema & MCP Transport Tests
# ---------------------------------------------------------------------------


class ACPSchemaAndMCPTests(unittest.TestCase):
    def test_content_blocks_and_question_lossless_roundtrip(self) -> None:
        img = Image.new("RGBA", (4, 3), color=(10, 20, 30, 255))
        blocks: list[ContentBlock] = [
            TextContent(text="Inspect these inputs"),
            AudioContent(data="AAAA", mime_type="audio/wav"),
            ResourceLink(uri="https://example.com/spec.md", name="spec.md", mime_type="text/markdown"),
            EmbeddedResource(resource=TextResourceContents(uri="file:///tmp/notes.txt", text="hello world")),
            EmbeddedResource(resource=BlobResourceContents(uri="file:///tmp/raw.bin", blob="AQID")),
        ]
        for b in blocks:
            rebuilt = content_block_from_wire(b.to_wire())
            self.assertEqual(rebuilt.to_wire(), b.to_wire())

        q = Question(["First line", img, *blocks])
        acp_blocks = q.to_acp_blocks()
        self.assertEqual(len(acp_blocks), 7)
        self.assertIsInstance(acp_blocks[1], ImageContent)
        q2 = Question.from_acp_blocks(acp_blocks)
        self.assertEqual(len(q2.images()), 1)
        self.assertEqual(q2.images()[0].size, (4, 3))
        roundtripped = q2.to_acp_blocks()
        self.assertEqual([b.type for b in roundtripped], [b.type for b in acp_blocks])
        legacy_json = q2.get_json()
        self.assertTrue(any(part["type"] == "image_url" for part in legacy_json))
        self.assertTrue(any(part["type"] == "text" and "hello world" in part["text"] for part in legacy_json))

    def test_all_session_update_variants_wire_roundtrip(self) -> None:
        tc = ToolCall(
            tool_call_id="call-1",
            title="Edit foo.py",
            name="Edit",
            kind="edit",
            status="in_progress",
            content=[
                ToolCallDiff(path="/repo/foo.py", old_text="a = 1\n", new_text="a = 2\n"),
                ToolCallBlockContent(content=TextContent(text="patched")),
                ToolCallTerminal(terminal_id="term-1"),
            ],
            locations=[ToolCallLocation(path="/repo/foo.py", line=10)],
            raw_input={"path": "/repo/foo.py"},
        )
        cfg_update = ConfigOptionUpdate(
            config_options=(
                SessionConfigSelect(
                    id="thinking",
                    name="Thinking",
                    category="thought_level",
                    current_value="high",
                    options=(SessionConfigSelectOption("low", "Low"), SessionConfigSelectOption("high", "High")),
                ),
                SessionConfigSelect(
                    id="model",
                    name="Model",
                    category="model",
                    current_value="m1",
                    options=(
                        SessionConfigSelectGroup(
                            group="g1",
                            name="Group 1",
                            options=(SessionConfigSelectOption("m1", "Model 1"),),
                        ),
                    ),
                ),
                SessionConfigBoolean(id="fast", name="Fast", current_value=True),
            )
        )
        variants: tuple[SessionUpdate, ...] = (
            UserMessageChunk(content=TextContent(text="hi"), message_id="m-u1"),
            AgentMessageChunk(content=TextContent(text="hello"), message_id="m-a1"),
            AgentThoughtChunk(content=TextContent(text="thinking..."), message_id="m-t1"),
            ToolCallStart(tool_call=tc),
            ToolCallProgress(
                tool_call_update=ToolCallUpdate(
                    tool_call_id="call-1",
                    status="completed",
                    raw_output={"ok": True},
                )
            ),
            PlanSnapshot(entries=(PlanEntry(content="Step 1", priority="high", status="in_progress"),)),
            PlanStructuredUpdate(plan={"id": "plan-1", "title": "Step 2"}),
            PlanRemovedUpdate(plan_id="plan-1"),
            AvailableCommandsUpdate(available_commands=(AvailableCommand(name="compact", description="Compact"),)),
            CurrentModeUpdate(current_mode_id="auto"),
            cfg_update,
            SessionInfoUpdate(title="My Session", updated_at="2026-12-02T00:00:00Z"),
            UsageUpdate(used=1200, size=200000, cost=Cost(amount=0.042, currency="USD")),
            CustomSessionUpdate(session_update="vendor_custom", payload={"x": 1}),
        )
        for upd in variants:
            wire = upd.to_wire()
            parsed = session_update_from_wire(wire)
            self.assertEqual(parsed.to_wire(), wire)

        for opt in cfg_update.config_options:
            self.assertEqual(config_option_from_wire(opt.to_wire()).to_wire(), opt.to_wire())

    def test_mcp_stdio_http_sse_acp_conversion_and_serializers(self) -> None:
        servers_wire: tuple[ACPMcpServer, ...] = (
            McpServerStdio(name="local", command="python3", args=("-m", "srv"), env=(EnvVariable("K", "V"),)),
            McpServerHttp(name="remote_http", url="https://mcp.example.com/http", headers=(HttpHeader("Authorization", "Bearer tok"),)),
            McpServerSse(name="remote_sse", url="https://mcp.example.com/sse", headers=(HttpHeader("X-Key", "abc"),)),
            McpServerAcp(name="nested_acp", server_id="acp-1"),
        )
        for srv in servers_wire:
            self.assertEqual(mcp_server_from_wire(srv.to_wire()).to_wire(), srv.to_wire())

        ts_map = acp_to_mcp_servers(servers_wire[:3])
        self.assertEqual(set(ts_map.keys()), {"local", "remote_http", "remote_sse"})
        re_acp = mcp_servers_to_acp(ts_map)
        self.assertEqual(len(re_acp), 3)

        rendered = runtime_mcp.render_mcp_servers(ts_map)["mcpServers"]
        http_entry = cast(Mapping[str, object], rendered["remote_http"])
        self.assertEqual(http_entry["url"], "https://mcp.example.com/http")
        flags = runtime_mcp.codex_config_flags(ts_map)
        joined = " ".join(flags)
        self.assertIn("mcp_servers.remote_http=", joined)
        self.assertIn("mcp_servers.local=", joined)

        u = Usage(input_tokens=100, cached_input_tokens=25, output_tokens=50, reasoning_output_tokens=10, total_tokens=150)
        acp_u = ACPUsage.from_wirecap_usage(u)
        self.assertEqual(acp_u.to_wirecap_usage().total_tokens, 150)
        self.assertEqual(acp_u.thought_tokens, 10)


# ---------------------------------------------------------------------------
# 2. Local FileSystem & Terminal Host Capability Tests
# ---------------------------------------------------------------------------


class LocalHostCapabilitiesTests(unittest.TestCase):
    def test_filesystem_line_slicing_write_and_root_confinement(self) -> None:
        with tempfile.TemporaryDirectory(prefix="acp-fs-") as tmp:
            fs = LocalFileSystemHandler(allowed_roots=[tmp], allow_write=True)
            target = str(Path(tmp) / "sub" / "sample.txt")
            fs.write_text_file("s1", target, "line1\nline2\nline3\nline4\n")
            self.assertEqual(fs.read_text_file("s1", target, line=2, limit=2), "line2\nline3\n")
            with self.assertRaises(ACPError):
                _ = fs.read_text_file("s1", "/etc/passwd")
            ro_fs = LocalFileSystemHandler(allowed_roots=[tmp], allow_write=False)
            with self.assertRaises(ACPError):
                ro_fs.write_text_file("s1", target, "blocked")

    def test_utf8_tail_truncate_and_terminal_lifecycle(self) -> None:
        rocket_str = "abc🚀🚀🚀xyz"
        encoded = rocket_str.encode("utf-8")
        for limit in range(1, len(encoded) + 2):
            truncated, was_trunc = utf8_tail_truncate(encoded, limit)
            self.assertTrue(rocket_str.endswith(truncated))
            if limit < len(encoded):
                self.assertTrue(was_trunc)

        with tempfile.TemporaryDirectory(prefix="acp-term-") as tmp:
            mgr = LocalTerminalManager()
            try:
                tid = mgr.create(
                    "s1",
                    sys.executable,
                    args=("-c", "import os; print('Rocket🚀:' + os.environ.get('ACP_TVAR', ''))"),
                    env=(EnvVariable("ACP_TVAR", "ok"),),
                    cwd=tmp,
                    output_byte_limit=12,
                )
                exit_st = mgr.wait_for_exit("s1", tid)
                self.assertEqual(exit_st.exit_code, 0)
                out = mgr.output("s1", tid)
                self.assertTrue(out.truncated)
                self.assertIn("ok", out.output)
                mgr.release("s1", tid)

                sleeper = mgr.create("s1", sys.executable, args=("-c", "import time; time.sleep(60)"), cwd=tmp)
                mgr.kill("s1", sleeper)
                killed_st = mgr.wait_for_exit("s1", sleeper)
                self.assertTrue(killed_st.exit_code != 0 or killed_st.signal is not None)
                mgr.release("s1", sleeper)
            finally:
                mgr.close_all()


# ---------------------------------------------------------------------------
# 3. Full End-to-End Subprocess Wire Round-Trip (SubprocessACPDriver <-> ACPServer)
# ---------------------------------------------------------------------------


_FIXTURE_SERVER_SCRIPT: Final = textwrap.dedent('''\
    from __future__ import annotations
    import os
    import sys
    import threading
    from pathlib import Path
    from collections.abc import Sequence

    ROOT = Path(sys.argv[1])
    sys.path[:0] = [
        str(ROOT / "antigravity"),
        str(ROOT / "claude"),
        str(ROOT / "codex"),
        str(ROOT / "kimi"),
        str(ROOT),
    ]

    from wirecap.decode.turns import Usage
    from wirecap.runtime.acp import (
        ACPBackendDriver,
        ACPError,
        ACPMcpServer,
        ACPServer,
        ACPSession,
        ACPUsage,
        AgentCapabilities,
        AgentMessageChunk,
        AgentThoughtChunk,
        ConfigOptionUpdate,
        ContentBlock,
        Cost,
        CurrentModeUpdate,
        ElicitationRequest,
        Implementation,
        InitializeRequest,
        InitializeResponse,
        ListSessionsResponse,
        McpCapabilities,
        PermissionOption,
        PermissionSelected,
        PlanEntry,
        PlanSnapshot,
        PromptCapabilities,
        PromptInput,
        PromptResponse,
        RequestPermissionRequest,
        SessionCapabilities,
        SessionConfigOption,
        SessionConfigSelect,
        SessionConfigSelectOption,
        SessionInfo,
        SessionMode,
        SessionModeState,
        SessionNotification,
        SessionSetupState,
        SessionUpdate,
        TextContent,
        ToolCall,
        ToolCallProgress,
        ToolCallStart,
        ToolCallUpdate,
        TurnAccumulator,
        TurnStream,
        UsageUpdate,
        UserMessageChunk,
        resolve_permission,
    )
    from wirecap.types import JSONObject


    class FixtureDriver(ACPBackendDriver):
        backend_name = "fixture"

        def __init__(self) -> None:
            super().__init__(timeout=30.0)
            self.modes: dict[str, str] = {}
            self.models: dict[str, str] = {}
            self.history_map: dict[str, list[tuple[str, str]]] = {}
            self.cancels: dict[str, threading.Event] = {}
            self.steered: dict[str, list[str]] = {}
            self.sys_msgs: dict[str, list[str]] = {}
            self._seq = 0

        def _opts(self, sid: str) -> tuple[SessionConfigOption, ...]:
            return (
                SessionConfigSelect(
                    id="mode", name="Mode", category="mode",
                    current_value=self.modes.get(sid, "default"),
                    options=(SessionConfigSelectOption("default", "Default"), SessionConfigSelectOption("auto", "Auto")),
                ),
                SessionConfigSelect(
                    id="model", name="Model", category="model",
                    current_value=self.models.get(sid, "fixture-v1"),
                    options=(SessionConfigSelectOption("fixture-v1", "V1"), SessionConfigSelectOption("fixture-v2", "V2")),
                ),
            )

        def _setup(self, sid: str) -> SessionSetupState:
            return SessionSetupState(
                session_id=sid,
                modes=SessionModeState(
                    current_mode_id=self.modes.get(sid, "default"),
                    available_modes=(SessionMode("default", "Default"), SessionMode("auto", "Auto")),
                ),
                config_options=self._opts(sid),
            )

        def initialize(self, request: InitializeRequest | None = None) -> InitializeResponse:
            return InitializeResponse(
                protocol_version=1,
                agent_capabilities=AgentCapabilities(
                    load_session=True,
                    prompt_capabilities=PromptCapabilities(image=True, audio=True, embedded_context=True),
                    mcp_capabilities=McpCapabilities(http=True, sse=True),
                    session_capabilities=SessionCapabilities(
                        list=True, resume=True, close=True, delete=True, fork=True, additional_directories=True
                    ),
                ),
                agent_info=Implementation(name="fixture-acp", version="1.0.0"),
            )

        def _create_session(self, cwd: str, *, additional_directories: Sequence[str] = (), mcp_servers: Sequence[ACPMcpServer] = (), meta: JSONObject | None = None) -> SessionSetupState:
            self._seq += 1
            sid = f"sess-{self._seq}"
            self.modes[sid] = "default"
            self.models[sid] = "fixture-v1"
            self.history_map[sid] = []
            return self._setup(sid)

        def _load_session_raw(self, session_id: str, cwd: str, *, additional_directories: Sequence[str] = (), mcp_servers: Sequence[ACPMcpServer] = (), meta: JSONObject | None = None) -> tuple[SessionSetupState, list[SessionUpdate]]:
            if session_id not in self.history_map:
                raise ACPError.resource_not_found(session_id)
            replayed: list[SessionUpdate] = []
            for user_t, agent_t in self.history_map[session_id]:
                u1 = UserMessageChunk(content=TextContent(text=user_t))
                a1 = AgentMessageChunk(content=TextContent(text=agent_t))
                replayed.extend([u1, a1])
                self._route_session_notification(SessionNotification(session_id=session_id, update=u1))
                self._route_session_notification(SessionNotification(session_id=session_id, update=a1))
            return self._setup(session_id), replayed

        def list_sessions(self, *, cwd: str | os.PathLike[str] | None = None, cursor: str | None = None, meta: JSONObject | None = None) -> ListSessionsResponse:
            return ListSessionsResponse(
                sessions=tuple(SessionInfo(session_id=k, cwd=str(cwd or "/tmp"), title=f"Title {k}") for k in sorted(self.history_map))
            )

        def _fork_session_raw(self, session_id: str, cwd: str, *, additional_directories: Sequence[str] = (), mcp_servers: Sequence[ACPMcpServer] | None = None, meta: JSONObject | None = None) -> SessionSetupState:
            self._seq += 1
            new_id = f"sess-{self._seq}"
            self.modes[new_id] = self.modes.get(session_id, "default")
            self.models[new_id] = self.models.get(session_id, "fixture-v1")
            self.history_map[new_id] = list(self.history_map.get(session_id, []))
            return self._setup(new_id)

        def delete_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
            self.history_map.pop(session_id, None)
            self._unregister_session(session_id)

        def set_session_mode(self, session_id: str, mode_id: str, *, meta: JSONObject | None = None) -> None:
            self.modes[session_id] = mode_id
            self._route_session_notification(SessionNotification(session_id=session_id, update=CurrentModeUpdate(current_mode_id=mode_id)))

        def set_session_model(self, session_id: str, model_id: str, *, meta: JSONObject | None = None) -> None:
            self.models[session_id] = model_id
            self._route_session_notification(SessionNotification(session_id=session_id, update=ConfigOptionUpdate(config_options=self._opts(session_id))))

        def set_session_config_option(self, session_id: str, config_id: str, value: str | bool, *, meta: JSONObject | None = None) -> tuple[SessionConfigOption, ...]:
            if config_id == "mode":
                self.set_session_mode(session_id, str(value))
            elif config_id == "model":
                self.set_session_model(session_id, str(value))
            return self._opts(session_id)

        def cancel_session(self, session_id: str, *, meta: JSONObject | None = None) -> None:
            ev = self.cancels.get(session_id)
            if ev is not None:
                ev.set()

        def steer_session(self, session_id: str, prompt: PromptInput) -> None:
            txt = prompt if isinstance(prompt, str) else "steered"
            self.steered.setdefault(session_id, []).append(txt)

        def send_system_message(self, session_id: str, text: str) -> str:
            self.sys_msgs.setdefault(session_id, []).append(text)
            return f"sys-{len(self.sys_msgs[session_id])}"

        def start_prompt_stream(self, session: ACPSession, blocks: Sequence[ContentBlock], *, timeout: float | None = None, meta: JSONObject | None = None) -> TurnStream:
            cancel_ev = threading.Event()
            self.cancels[session.session_id] = cancel_ev
            acc = TurnAccumulator(session.session_id)
            stream = TurnStream(lambda: cancel_ev.set())
            session._active_stream = stream
            text_in = " ".join(b.text for b in blocks if isinstance(b, TextContent))

            def _emit(u: SessionUpdate) -> None:
                acc.feed(u)
                self._route_session_notification(SessionNotification(session_id=session.session_id, update=u))

            def _work() -> None:
                try:
                    if text_in == "hang_until_cancel":
                        cancel_ev.wait(timeout=10.0)
                        resp = PromptResponse(stop_reason="cancelled")
                        stream.finish(resp, acc.build(resp, model=self.models[session.session_id], mode=self.modes[session.session_id], workspace=session.cwd))
                        return

                    _emit(AgentThoughtChunk(content=TextContent(text="planning host checks")))
                    _emit(PlanSnapshot(entries=(PlanEntry(content="Run host reverse RPCs", status="in_progress"),)))

                    perm = resolve_permission(
                        RequestPermissionRequest(
                            session_id=session.session_id,
                            tool_call=ToolCallUpdate(tool_call_id="tc-host", title="Write & run", kind="execute", status="pending"),
                            options=(PermissionOption("allow_once", "Allow", "allow_once"), PermissionOption("reject_once", "Reject", "reject_once")),
                        ),
                        self.handlers.permission_policy,
                        cancelled=cancel_ev,
                    )
                    allowed = isinstance(perm.outcome, PermissionSelected) and perm.outcome.option_id == "allow_once"

                    fs_read = ""
                    term_out = ""
                    elic_val = ""
                    if allowed and self.handlers.fs_handler is not None:
                        target_file = str(Path(session.cwd) / "roundtrip.txt")
                        self.handlers.fs_handler.write_text_file(session.session_id, target_file, "alpha\\nbeta\\ngamma\\n")
                        fs_read = self.handlers.fs_handler.read_text_file(session.session_id, target_file, line=2, limit=1).strip()
                    if allowed and self.handlers.terminal_handler is not None:
                        tid = self.handlers.terminal_handler.create(session.session_id, sys.executable, args=("-c", "print('term_ok')"), cwd=session.cwd)
                        _ = self.handlers.terminal_handler.wait_for_exit(session.session_id, tid)
                        term_out = self.handlers.terminal_handler.output(session.session_id, tid).output.strip()
                        self.handlers.terminal_handler.release(session.session_id, tid)
                    if allowed and self.handlers.elicitation_handler is not None:
                        er = self.handlers.elicitation_handler(ElicitationRequest(mode="form", message="Pick tag", session_id=session.session_id))
                        if er.action == "accept" and er.content:
                            elic_val = str(er.content.get("tag") or "")

                    _emit(ToolCallStart(tool_call=ToolCall(tool_call_id="tc-host", title="Host checks", kind="execute", status="in_progress")))
                    _emit(ToolCallProgress(tool_call_update=ToolCallUpdate(tool_call_id="tc-host", status="completed")))
                    reply = f"reply:{text_in}|fs={fs_read}|term={term_out}|elic={elic_val}|steered={len(self.steered.get(session.session_id, []))}|sys={len(self.sys_msgs.get(session.session_id, []))}"
                    _emit(AgentMessageChunk(content=TextContent(text=reply)))
                    _emit(UsageUpdate(used=42, size=1000, cost=Cost(amount=0.01, currency="USD")))
                    self.history_map[session.session_id].append((text_in, reply))
                    u = Usage(input_tokens=20, output_tokens=22, total_tokens=42)
                    resp = PromptResponse(stop_reason="end_turn", usage=ACPUsage.from_wirecap_usage(u))
                    stream.finish(resp, acc.build(resp, model=self.models[session.session_id], mode=self.modes[session.session_id], workspace=session.cwd, wire_usage=u, total_cost_usd=0.01))
                except BaseException as exc:
                    stream.fail(exc)
                finally:
                    session._active_stream = None

            threading.Thread(target=_work, daemon=True).start()
            return stream


    ACPServer(FixtureDriver()).serve_forever()
''')


class SubprocessWireRoundTripTests(unittest.TestCase):
    def test_full_stdio_wire_roundtrip_reverse_rpc_cancel_and_extensions(self) -> None:
        with tempfile.TemporaryDirectory(prefix="acp-wire-") as tmp:
            server_py = Path(tmp) / "fixture_server.py"
            _ = server_py.write_text(_FIXTURE_SERVER_SCRIPT, encoding="utf-8")

            perm_calls: list[str] = []

            def on_perm(req: RequestPermissionRequest) -> RequestPermissionResponse:
                perm_calls.append(req.tool_call.tool_call_id)
                return RequestPermissionResponse(outcome=PermissionSelected(option_id="allow_once"))

            def on_elic(req: ElicitationRequest) -> ElicitationResponse:
                self.assertEqual(req.message, "Pick tag")
                return ElicitationResponse(action="accept", content={"tag": "v1"})

            handlers = ACPClientHandlers.local_defaults(
                workspace=tmp,
                permission_policy=on_perm,
                elicitation_handler=on_elic,
            )

            with SubprocessACPDriver(
                [sys.executable, str(server_py), str(_ROOT)],
                cwd=tmp,
                handlers=handlers,
                timeout=20.0,
            ) as client:
                init = client.initialize()
                self.assertEqual(init.protocol_version, 1)
                assert init.agent_info is not None
                self.assertEqual(init.agent_info.name, "fixture-acp")
                self.assertTrue(init.agent_capabilities.load_session)

                sess = client.new_session(cwd=tmp)
                self.assertEqual(sess.current_mode, "default")
                sess.set_mode("auto")
                self.assertEqual(sess.current_mode, "auto")
                sess.set_model("fixture-v2")
                self.assertEqual(sess.current_model, "fixture-v2")
                _ = sess.set_config_option("mode", "default")

                status_obj = cast(Mapping[str, JSONValue], sess.ext_request("_tasksolver/status", {}))
                self.assertEqual(status_obj["backend"], "fixture")
                _ = sess.ext_request("_tasksolver/steer", {"sessionId": sess.session_id, "text": "nudge"})
                sys_ack = cast(Mapping[str, JSONValue], sess.ext_request("_tasksolver/system_message", {"sessionId": sess.session_id, "text": "sys-note"}))
                self.assertEqual(sys_ack["messageId"], "sys-1")

                res = sess.prompt("hello")
                self.assertEqual(perm_calls, ["tc-host"])
                self.assertEqual(
                    res.text,
                    "reply:hello|fs=beta|term=term_ok|elic=v1|steered=1|sys=1",
                )
                self.assertEqual(res.thoughts, "planning host checks")
                self.assertEqual(res.usage.total_tokens, 42)
                self.assertAlmostEqual(res.total_cost_usd or 0.0, 0.01)

                telem = cast(Mapping[str, JSONValue], sess.ext_request("_tasksolver/turn_telemetry", {"sessionId": sess.session_id}))
                self.assertEqual(telem["stopReason"], "end_turn")

                listed = client.list_sessions(cwd=tmp)
                self.assertEqual(len(listed.sessions), 1)
                forked = sess.fork(cwd=tmp)
                self.assertNotEqual(forked.session_id, sess.session_id)
                forked.delete()
                sess.close()

                loaded = client.load_session(listed.sessions[0].session_id, cwd=tmp)
                self.assertEqual(len(loaded.replayed_updates), 2)
                self.assertIsInstance(loaded.replayed_updates[0], UserMessageChunk)
                self.assertIsInstance(loaded.replayed_updates[1], AgentMessageChunk)

                cancel_stream = loaded.prompt_stream("hang_until_cancel")
                time.sleep(0.1)
                cancel_stream.cancel()
                cancelled_res = cancel_stream.result(timeout=5.0)
                self.assertEqual(cancelled_res.stop_reason, "cancelled")

                loaded.delete()
                self.assertEqual(len(client.list_sessions(cwd=tmp).sessions), 0)


# ---------------------------------------------------------------------------
# 4. Live Bundled Binary Handshakes (`kimi acp` & `agy acp`)
# ---------------------------------------------------------------------------


class BundledBinaryACPHandshakeTests(unittest.TestCase):
    def test_bundled_kimi_acp_handshake_and_session_setup(self) -> None:
        from pykimi._env import KIMI_MAIN
        from pykimi.acp import KimiACPDriver

        if not os.path.isfile(KIMI_MAIN):
            self.fail(f"Bundled kimi-code entrypoint missing: {KIMI_MAIN}")

        with tempfile.TemporaryDirectory(prefix="kimi-acp-test-") as tmp:
            kimi_home = Path(tmp) / "kimi-home"
            ws = Path(tmp) / "ws"
            ws.mkdir()
            with KimiACPDriver(
                api_key="offline-placeholder-key",
                model="kimi-k2-5",
                workspace=ws,
                kimi_home=kimi_home,
                timeout=25.0,
            ) as driver:
                init = driver.initialize()
                self.assertEqual(init.protocol_version, 1)
                self.assertTrue(init.agent_capabilities.load_session)
                sess = driver.new_session(cwd=ws)
                self.assertTrue(bool(sess.session_id))
                self.assertIsNotNone(sess.modes)
                sess.set_mode("plan")
                self.assertEqual(sess.current_mode, "plan")
                listed = driver.list_sessions(cwd=ws)
                self.assertIsInstance(listed.sessions, tuple)
                sess.close()

    def test_bundled_agy_acp_handshake_and_system_message_channel(self) -> None:
        from pyagy._env import LIBAGY
        from pyagy.acp import AgyACPDriver, _VENDOR_AGY

        if not (os.path.isfile(_VENDOR_AGY) and os.path.isfile(LIBAGY)):
            self.skipTest("Proprietary agy binary is omitted in redistributable-only envs")

        with tempfile.TemporaryDirectory(prefix="agy-acp-test-") as tmp:
            ws = Path(tmp) / "ws"
            ws.mkdir()
            with AgyACPDriver(
                workspace=ws,
                data_dir=str(Path(tmp) / "agy-data"),
                app_data_dir="pyagy-acp-test",
                trust=False,
                enable_system_messages=True,
                timeout=25.0,
            ) as driver:
                init = driver.initialize()
                self.assertEqual(init.protocol_version, 1)
                self.assertIsNotNone(driver._sysmsg_channel)


# ---------------------------------------------------------------------------
# 5. ClaudeACPDriver, CodexACPDriver, DirectModelACPDriver & Agent Superset Tests
# ---------------------------------------------------------------------------


@dataclass
class _FakeTextBlock:
    text: str


@dataclass
class _FakeThinkingBlock:
    thinking: str


@dataclass
class _FakeToolUseBlock:
    id: str
    name: str
    input: dict[str, JSONValue]


@dataclass
class _FakeToolResultBlock:
    tool_use_id: str
    content: str
    is_error: bool = False


@dataclass
class _FakeStreamEvent:
    uuid: str
    session_id: str
    event: dict[str, JSONValue]
    parent_tool_use_id: str | None = None


@dataclass
class _FakeAssistantMessage:
    content: list[object]
    model: str = "claude-sonnet-4-6"
    parent_tool_use_id: str | None = None


@dataclass
class _FakeUserMessage:
    content: str | list[object]
    parent_tool_use_id: str | None = None


@dataclass
class _FakeSystemMessage:
    subtype: str
    data: JSONObject


@dataclass
class _FakeResultMessage:
    session_id: str
    subtype: str = "success"
    is_error: bool = False
    result: str | None = None
    total_cost_usd: float | None = 0.015
    usage: JSONObject = field(default_factory=lambda: {"input_tokens": 12, "cache_read_input_tokens": 4, "output_tokens": 6})
    stop_reason: str | None = "end_turn"
    terminal_reason: str | None = "completed"


@dataclass
class _FakeSessionInfo:
    session_id: str
    summary: str
    last_modified: int
    file_size: int | None = 128
    custom_title: str | None = None
    first_prompt: str | None = "hello"
    git_branch: str | None = "main"
    cwd: str | None = "/tmp"
    tag: str | None = None
    created_at: int | None = 1000


@dataclass
class _FakeSessionMessage:
    type: Literal["user", "assistant"]
    uuid: str
    session_id: str
    message: JSONObject


type _CanUseFn = Callable[[str, Mapping[str, JSONValue], SimpleNamespace], Awaitable[object]]
type _ApprovalFn = Callable[[str, dict[str, JSONValue] | None], dict[str, JSONValue]]


class _FakeClaudeClient:
    def __init__(self, owner: _FakeClaudeACPSDK, options: SimpleNamespace) -> None:
        self._owner = owner
        self.options = options
        self._last_prompt = ""
        self._hang = False
        self._cancel_wait = asyncio.Event()

    async def __aenter__(self) -> _FakeClaudeClient:
        self._owner.entered += 1
        return self

    async def __aexit__(self, *_: object) -> None:
        self._owner.exited += 1

    async def set_permission_mode(self, mode: str) -> None:
        self._owner.modes_set.append(mode)

    async def set_model(self, model: str | None = None) -> None:
        self._owner.models_set.append(model)

    async def interrupt(self) -> None:
        self._owner.interrupted += 1
        self._cancel_wait.set()

    async def get_server_info(self) -> JSONObject | None:
        return {"commands": []}

    async def query(self, prompt: str | AsyncIterator[JSONObject], session_id: str = "default") -> None:
        _ = session_id
        if isinstance(prompt, str):
            self._last_prompt = prompt
        else:
            items = [m async for m in prompt]
            self._last_prompt = str(items)
        self._hang = self._last_prompt == "hang"
        self._cancel_wait = asyncio.Event()

    async def receive_messages(self) -> AsyncIterator[object]:
        async for item in self.receive_response():
            yield item

    async def receive_response(self) -> AsyncIterator[object]:
        self._owner.turns_run += 1
        sid = str(getattr(self.options, "session_id", None) or getattr(self.options, "resume", None) or "s-claude")
        yield _FakeSystemMessage("init", {"session_id": sid, "slash_commands": ["compact", "review"]})
        if self._hang:
            _ = await self._cancel_wait.wait()
            yield _FakeResultMessage(session_id=sid, terminal_reason="aborted_streaming", result="")
            return

        can_use_raw = getattr(self.options, "can_use_tool", None)
        if callable(can_use_raw):
            can_use = cast(_CanUseFn, can_use_raw)
            ctx = SimpleNamespace(
                tool_use_id="tu-1", title="Run echo", display_name="Bash",
                description=None, decision_reason=None, blocked_path=None,
            )
            _ = await can_use("Bash", {"command": "echo hi"}, ctx)
            q_ctx = SimpleNamespace(
                tool_use_id="tu-ask", title="Ask user", display_name="AskUserQuestion",
                description=None, decision_reason=None, blocked_path=None,
            )
            _ = await can_use("AskUserQuestion", {"questions": [{"question": "Approve?"}]}, q_ctx)

        if self._last_prompt.endswith("bad_once") and self._owner.turns_run == 1:
            yield _FakeStreamEvent("u1", sid, {"type": "message_start"})
            yield _FakeStreamEvent("u1", sid, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "not_an_int"}})
            yield _FakeAssistantMessage([_FakeTextBlock("not_an_int")])
            yield _FakeResultMessage(session_id=sid, result="not_an_int")
            return

        yield _FakeStreamEvent("u2", sid, {"type": "message_start"})
        yield _FakeStreamEvent("u2", sid, {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "deep "}})
        yield _FakeStreamEvent("u2", sid, {"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "thought"}})
        yield _FakeStreamEvent("u2", sid, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "4"}})
        yield _FakeStreamEvent("u2", sid, {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "2"}})
        yield _FakeAssistantMessage([
            _FakeThinkingBlock("deep thought"),
            _FakeToolUseBlock("tu-todo", "TodoWrite", {"todos": [{"content": "Compute 42", "status": "completed", "priority": "high"}]}),
            _FakeToolUseBlock("tu-edit", "Edit", {"file_path": "/tmp/a.py", "old_string": "1", "new_string": "42"}),
            _FakeTextBlock("42"),
        ])
        yield _FakeUserMessage([_FakeToolResultBlock("tu-edit", "updated", is_error=False)])
        yield _FakeResultMessage(session_id=sid, result="42")


class _FakeClaudeACPSDK:
    def __init__(self) -> None:
        self.__version__ = "0.2.test"
        self.SystemMessage = _FakeSystemMessage
        self.AssistantMessage = _FakeAssistantMessage
        self.UserMessage = _FakeUserMessage
        self.ResultMessage = _FakeResultMessage
        self.StreamEvent = _FakeStreamEvent
        self.TextBlock = _FakeTextBlock
        self.ThinkingBlock = _FakeThinkingBlock
        self.ToolUseBlock = _FakeToolUseBlock
        self.ToolResultBlock = _FakeToolResultBlock
        self.entered = 0
        self.exited = 0
        self.interrupted = 0
        self.modes_set: list[str] = []
        self.models_set: list[str | None] = []
        self.turns_run = 0
        self.deleted: list[str] = []

        def _allow(**kw: object) -> SimpleNamespace:
            return SimpleNamespace(behavior="allow", **kw)

        def _deny(**kw: object) -> SimpleNamespace:
            return SimpleNamespace(behavior="deny", **kw)

        self.PermissionResultAllow = _allow
        self.PermissionResultDeny = _deny

    def ClaudeAgentOptions(self, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(**kwargs)

    def ClaudeSDKClient(self, *, options: SimpleNamespace) -> _FakeClaudeClient:
        return _FakeClaudeClient(self, options)

    def list_sessions(self, directory: str | None = None, limit: int | None = None, offset: int = 0, include_worktrees: bool = True) -> list[_FakeSessionInfo]:
        _ = (limit, offset, include_worktrees)
        return [_FakeSessionInfo(session_id="saved-1", summary="Saved Session", last_modified=1_700_000_000_000, cwd=directory or "/tmp")]

    def get_session_messages(self, session_id: str, directory: str | None = None, limit: int | None = None, offset: int = 0) -> list[_FakeSessionMessage]:
        _ = (directory, limit, offset)
        return [
            _FakeSessionMessage("user", "m1", session_id, {"role": "user", "content": "What is 6*7?"}),
            _FakeSessionMessage("assistant", "m2", session_id, {"role": "assistant", "content": [{"type": "thinking", "thinking": "calc"}, {"type": "text", "text": "42"}]}),
        ]

    def fork_session(self, session_id: str, directory: str | None = None, up_to_message_id: str | None = None, title: str | None = None) -> SimpleNamespace:
        _ = (directory, up_to_message_id, title)
        return SimpleNamespace(session_id=f"{session_id}-forked")

    def delete_session(self, session_id: str, directory: str | None = None) -> None:
        _ = directory
        self.deleted.append(session_id)


class ClaudeCodexAndAgentSupersetTests(unittest.TestCase):
    def test_claude_acp_driver_persistent_actor_streaming_and_agent_parse_retry(self) -> None:
        import pyclaude.acp as claude_acp_mod
        import pyclaude.client as claude_client_mod

        fake_sdk = _FakeClaudeACPSDK()
        perm_seen: list[str] = []
        elic_seen: list[str] = []

        def on_perm(req: RequestPermissionRequest) -> RequestPermissionResponse:
            perm_seen.append(req.tool_call.tool_call_id)
            return RequestPermissionResponse(outcome=PermissionSelected(option_id="allow_once"))

        def on_elic(req: ElicitationRequest) -> ElicitationResponse:
            elic_seen.append(req.message)
            return ElicitationResponse(action="accept", content={"Approve?": "yes"})

        handlers = ACPClientHandlers(permission_policy=on_perm, elicitation_handler=on_elic)

        with tempfile.TemporaryDirectory(prefix="claude-acp-ws-") as ws, \
             patch.object(claude_client_mod, "_load_sdk", return_value=fake_sdk), \
             patch.object(claude_acp_mod, "bundled_cli", return_value="/fixture/claude"):
            agent = Agent("test-key", make_int_task(), vision_model="claude-code-sonnet-4-6", workspace=ws)
            listed = agent.list_sessions(cwd=ws)
            self.assertEqual(listed.sessions[0].session_id, "saved-1")

            with agent.acp_session(cwd=ws, handlers=handlers) as sess:
                self.assertIsInstance(sess, TaskSolverACPSession)
                updates: list[SessionUpdate] = []
                ans, raw_msg, meta_list, _ = sess.run_once(
                    Question(["bad_once"]),
                    max_tries=1,
                    on_update=lambda n: updates.append(n.update),
                )
                assert isinstance(ans, IntAnswer)
                self.assertEqual(ans.value, 42)
                self.assertEqual(raw_msg, {"role": "assistant", "content": "42"})
                self.assertEqual(ans.explicit_reasoning_output, "deep thought")
                self.assertEqual(meta_list[0]["total_cost_usd"], 0.015)
                self.assertIn("tu-1", perm_seen)
                self.assertIn("Approve?", elic_seen)
                self.assertTrue(any(isinstance(u, AvailableCommandsUpdate) for u in updates))
                self.assertTrue(any(isinstance(u, PlanSnapshot) for u in updates))
                self.assertTrue(any(isinstance(u, ToolCallStart) for u in updates))

                sess.set_mode("acceptEdits")
                sess.set_model("claude-opus-4-7")
                self.assertEqual(fake_sdk.modes_set, ["acceptEdits"])
                self.assertEqual(fake_sdk.models_set, ["claude-opus-4-7"])

                hang_stream = sess.prompt_stream("hang")
                time.sleep(0.08)
                hang_stream.cancel()
                cancelled = hang_stream.result(timeout=5.0)
                self.assertEqual(cancelled.stop_reason, "cancelled")
                self.assertEqual(fake_sdk.interrupted, 1)
                self.assertEqual(fake_sdk.entered, 1)

            self.assertEqual(fake_sdk.exited, 1)

            with agent.acp_session(session_id="saved-1", load=True, cwd=ws) as loaded:
                self.assertEqual(len(loaded.replayed_updates), 3)
            with agent.fork_session("saved-1", cwd=ws) as forked:
                self.assertEqual(forked.session_id, "saved-1-forked")
            agent.delete_session("saved-1")
            self.assertEqual(fake_sdk.deleted, ["saved-1"])

    def test_codex_acp_driver_streaming_approvals_steer_and_cancel(self) -> None:
        from openai_codex.generated.v2_all import (
            AgentMessageDeltaNotification,
            AgentMessageThreadItem,
            CommandExecutionOutputDeltaNotification,
            CommandExecutionStatus,
            CommandExecutionThreadItem,
            ItemCompletedNotification,
            ItemStartedNotification,
            LegacyAppPathString,
            ReasoningTextDeltaNotification,
            ThreadItem,
            ThreadTokenUsage,
            ThreadTokenUsageUpdatedNotification,
            TokenUsageBreakdown,
            Turn,
            TurnCompletedNotification,
            TurnPlanStep,
            TurnPlanStepStatus,
            TurnPlanUpdatedNotification,
            TurnStatus,
        )
        import pycodex.acp as codex_acp_mod

        class FakeCodexRPC:
            def __init__(self) -> None:
                self._runtime_version = "0.173.0"
                self._proc = None
                self.approval_cb: _ApprovalFn | None = None
                self.steered: list[object] = []
                self.interrupted: list[tuple[str, str]] = []
                self.archived: list[str] = []
                self._notif_idx = 0

            def start(self) -> None:
                pass

            def initialize(self) -> dict[str, str]:
                return {"userAgent": "codex/0.173.0"}

            def thread_start(self, _params: JSONObject) -> SimpleNamespace:
                return SimpleNamespace(thread=SimpleNamespace(id="thr-1"))

            def thread_fork(self, _sid: str, _params: JSONObject) -> SimpleNamespace:
                return SimpleNamespace(thread=SimpleNamespace(id="thr-forked"))

            def thread_archive(self, sid: str) -> JSONObject:
                self.archived.append(sid)
                return {}

            def turn_start(self, _sid: str, _items: list[JSONObject], *, params: JSONObject) -> SimpleNamespace:
                _ = params
                self._notif_idx = 0
                return SimpleNamespace(turn=SimpleNamespace(id="turn-1"))

            def register_turn_notifications(self, _tid: str) -> None:
                pass

            def unregister_turn_notifications(self, _tid: str) -> None:
                pass

            def turn_steer(self, _sid: str, _tid: str, items: list[JSONObject]) -> JSONObject:
                self.steered.append(items)
                return {}

            def turn_interrupt(self, sid: str, tid: str) -> JSONObject:
                self.interrupted.append((sid, tid))
                return {}

            def next_turn_notification(self, tid: str) -> SimpleNamespace:
                self._notif_idx += 1
                idx = self._notif_idx
                if idx == 1:
                    if self.approval_cb is not None:
                        _ = self.approval_cb(
                            "item/commandExecution/requestApproval",
                            {"threadId": "thr-1", "turnId": tid, "itemId": "cmd-1", "command": "pytest"},
                        )
                    cmd_item = CommandExecutionThreadItem(
                        id="cmd-1",
                        command="pytest",
                        command_actions=[],
                        cwd=LegacyAppPathString("/tmp"),
                        status=CommandExecutionStatus.in_progress,
                        type="commandExecution",
                    )
                    return SimpleNamespace(
                        method="item/started",
                        payload=ItemStartedNotification(
                            item=ThreadItem(cmd_item), started_at_ms=1, thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 2:
                    return SimpleNamespace(
                        method="item/commandExecution/outputDelta",
                        payload=CommandExecutionOutputDeltaNotification(
                            delta="1 passed\n", item_id="cmd-1", thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 3:
                    cmd_done = CommandExecutionThreadItem(
                        id="cmd-1",
                        command="pytest",
                        command_actions=[],
                        cwd=LegacyAppPathString("/tmp"),
                        aggregated_output="1 passed\n",
                        exit_code=0,
                        status=CommandExecutionStatus.completed,
                        type="commandExecution",
                    )
                    return SimpleNamespace(
                        method="item/completed",
                        payload=ItemCompletedNotification(
                            item=ThreadItem(cmd_done), completed_at_ms=2, thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 4:
                    return SimpleNamespace(
                        method="turn/plan/updated",
                        payload=TurnPlanUpdatedNotification(
                            plan=[TurnPlanStep(step="Verify tests", status=TurnPlanStepStatus.completed)],
                            thread_id="thr-1",
                            turn_id=tid,
                        ),
                    )
                if idx == 5:
                    return SimpleNamespace(
                        method="item/reasoning/textDelta",
                        payload=ReasoningTextDeltaNotification(
                            content_index=0, delta="Verified.", item_id="r-1", thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 6:
                    return SimpleNamespace(
                        method="item/agentMessage/delta",
                        payload=AgentMessageDeltaNotification(
                            delta="100", item_id="m-1", thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 7:
                    msg_done = AgentMessageThreadItem(id="m-1", text="100", type="agentMessage")
                    return SimpleNamespace(
                        method="item/completed",
                        payload=ItemCompletedNotification(
                            item=ThreadItem(msg_done), completed_at_ms=3, thread_id="thr-1", turn_id=tid
                        ),
                    )
                if idx == 8:
                    brk = TokenUsageBreakdown(
                        cached_input_tokens=2,
                        input_tokens=10,
                        output_tokens=5,
                        reasoning_output_tokens=3,
                        total_tokens=15,
                    )
                    return SimpleNamespace(
                        method="thread/tokenUsage/updated",
                        payload=ThreadTokenUsageUpdatedNotification(
                            thread_id="thr-1",
                            turn_id=tid,
                            token_usage=ThreadTokenUsage(last=brk, total=brk, model_context_window=128000),
                        ),
                    )
                return SimpleNamespace(
                    method="turn/completed",
                    payload=TurnCompletedNotification(
                        thread_id="thr-1",
                        turn=Turn(id=tid, items=[], status=TurnStatus.completed),
                    ),
                )

        fake_rpc = FakeCodexRPC()

        def _fake_codex_client(*, config: object, approval_handler: _ApprovalFn | None = None) -> FakeCodexRPC:
            _ = config
            fake_rpc.approval_cb = approval_handler
            return fake_rpc

        with tempfile.TemporaryDirectory(prefix="codex-acp-mock-") as tmp:
            fake_bin = Path(tmp) / "codex-bin"
            _ = fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            fake_bin.chmod(0o700)
            with patch("openai_codex.client.CodexClient", side_effect=_fake_codex_client), \
                 patch("openai_codex._initialize_metadata.validate_initialize_metadata", return_value=SimpleNamespace()), \
                 patch.object(codex_acp_mod, "_stop_client", return_value=0):
                driver = codex_acp_mod.CodexACPDriver(
                    workspace=tmp,
                    codex_bin=fake_bin,
                    capture=False,
                    permission_policy="allow_once",
                )
                with driver:
                    _ = driver.initialize()
                    sess = driver.new_session(cwd=tmp)
                    res = sess.prompt("run pytest")
                    self.assertEqual(res.text, "100")
                    self.assertEqual(res.thoughts, "Verified.")
                    self.assertEqual(res.usage.total_tokens, 15)
                    self.assertEqual(len(res.tool_calls), 1)
                    self.assertEqual(res.tool_calls[0].status, "completed")
                    self.assertEqual(len(res.plan), 1)

                    forked = sess.fork(cwd=tmp)
                    self.assertEqual(forked.session_id, "thr-forked")
                    driver.delete_session("thr-forked")
                    self.assertEqual(fake_rpc.archived, ["thr-forked"])

    def test_direct_model_acp_driver_and_agent_session_token(self) -> None:
        calls: list[str] = []

        class FakeHTTPModel:
            def __init__(self, task: TaskSpec) -> None:
                self.task = task
                self.model = "gpt-4o"

            def run_once(self, question: Question, max_tokens: int = 1000) -> tuple[ParsedAnswer, object, object, object]:
                return self.rough_guess(question, max_tokens=max_tokens)

            def rough_guess(self, question: Question, max_tokens: int = 1000) -> tuple[ParsedAnswer, object, object, object]:
                _ = max_tokens
                rendered = str(question)
                calls.append(rendered)
                reply = "not-int" if len(calls) == 1 else "7"
                parsed = self.task.answer_type.parser(reply)
                meta = [{"usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}, "reasoning_content": "step1"}]
                return parsed, {"role": "assistant", "content": reply}, meta, {}

        with patch("tasksolver.gpt4v.GPTModel") as mock_gpt:
            fake_backend = FakeHTTPModel(make_int_task())
            mock_gpt.return_value = fake_backend
            agent = Agent("k", make_int_task(), vision_model="gpt-4o")
            driver = agent.acp_client()
            s1 = TaskSolverACPSession.wrap(driver.new_session(cwd="/tmp"), task=agent.task, backend_label="gpt-4o")
            ans, msg, meta_list, _ = s1.run_once(Question(["give 7"]), max_tries=1)
            assert isinstance(ans, IntAnswer)
            self.assertEqual(ans.value, 7)
            self.assertEqual(msg["content"], "7")
            self.assertEqual(ans.explicit_reasoning_output, "step1")
            self.assertEqual(cast(Usage, meta_list[0]["usage"]).total_tokens, 7)

            forked = s1.fork(cwd="/tmp")
            loaded = driver.load_session(forked.session_id, cwd="/tmp")
            self.assertTrue(len(loaded.replayed_updates) >= 4)
            driver.close()

            resumed_agent = Agent("k", make_int_task(), vision_model="gpt-4o", session_token="custom-tok-123")
            self.assertEqual(resumed_agent.session_token, "custom-tok-123")

            with self.assertRaises(GPTMaxTriesExceededException):
                calls.clear()
                d2 = agent.acp_client()
                s2 = TaskSolverACPSession.wrap(d2.new_session(cwd="/tmp"), task=agent.task)
                try:
                    _ = s2.run_once(Question(["fail"]), max_tries=0)
                finally:
                    d2.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
