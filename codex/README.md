# Codex SDK and linked CLI

TaskSolver's `CodexModel` and `codex*` model IDs use the official Python SDK over
`codex app-server`. The SDK and Rust CLI ship from the same vendored upstream
snapshot. The CLI retains source patches at its HTTP boundary for native request,
response and usage capture through `wirecap` and its embedded CPython bridge.
Low-level `pycodex.ask` and `pycodex.Session` keep the exec/PTY interfaces.

For the native UI, run `pixi run python -m tasksolver.terminal codex`; it also works
alongside agy, Claude and Kimi screens, with simultaneous local and browser views.
Interactive launches, including `pycodex.Session`, use `--no-daemon`: the bundled
binary lacks the upstream daemon package layout, so its app-server and capture stay
owned by the screen or session. They also pass `-c check_for_update_on_startup=false`
(`pycodex._env.NO_UPDATE_CHECK`): the TUI otherwise checks for a newer release at
startup, and no environment variable turns that off. The pin is the update path. See [managed terminal screens](../README.md#managed-terminal-screens).

## Layout

- `vendor/` — the Codex repo at the release pinned in [`vendor.json`](vendor.json) (upstream tag and
  commit; Apache-2.0; `LICENSE` preserved). Kept pristine except our patch (below);
  `codex-rs/target/` is gitignored.
- `pycodex/` — the Python wrapper: `ask()`/`CodexResponse`/`CodexModel` + the in-process decode
  side `codex_process` (the `WIRE_MODULE` the embedded interpreter loads) + the OpenAI-Responses
  turn decoder `responses_decode`. `sdk.py` integrates the official Python SDK with the same
  linked binary, while `sdk_process.py` owns its subprocess group.
- `vendor/sdk/python/src/openai_codex/` — the official Python SDK from the same upstream
  snapshot, packaged unchanged with TaskSolver. Its dependencies are `pydantic>=2.12` and
  `packaging>=26.2`; TaskSolver supplies its own compiled CLI instead of installing the SDK's
  separate `openai-codex-cli-bin` runtime.

## The patch
The `vendor/codex-rs/wirecap/` crate loads `libwirecap_bridge.so` via `dlopen` (`RTLD_NOW | RTLD_GLOBAL`)
at startup only when `WIRE_ENABLE` is set (`WIRECAP_BRIDGE_LIB` names the shared library, falling
back to `libwirecap_bridge.so` beside the executable or `wirecap/native/build/libwirecap_bridge.so`),
so the compiled `codex` ELF carries no `libpython` or Boost link dependency and can be shared with
standalone CLI deployments. `cli/src/main.rs` starts and stops the bridge.
Each SSE or WebSocket transport owns a capture guard: it records the outgoing JSON before
compression, tags response events with the same request ID, and emits `codex_end` on completion,
error or cancellation. The recorded JSON is the request as sent: since 0.172.0 that includes the
private connector results upstream attaches to `executed_tool_calls` rows and keeps out of its own
traces, so treat a capture file accordingly. The Python decoder accumulates each ID separately, so concurrent
requests cannot merge their text or exchange request metadata. Both transports use the same
Responses event decoder.

TaskSolver changes these upstream files (Apache-2.0 §4(b)): it adds the `codex-rs/wirecap/`
crate (`Cargo.toml`, `build.rs`, `src/lib.rs`) and modifies `codex-rs/Cargo.toml` and
`Cargo.lock` (the workspace member and its dependency); `cli/Cargo.toml`, `cli/build.rs` and
`cli/src/main.rs` (link flags, bridge start and stop); `codex-api/Cargo.toml`,
`src/endpoint/responses.rs`, `src/endpoint/responses_websocket.rs`, `src/sse/mod.rs` and
`src/sse/responses.rs` (the capture guards); and `core/Cargo.toml`. Every other file is the
release pinned in [`vendor.json`](vendor.json).

Keep these transport-boundary patches when updating the vendored snapshot.
`python3 tools/runtimes.py adopt codex [--version X.Y.Z]` replays them onto a new release with a
three-way merge against the pinned tag (`Cargo.lock` takes upstream's copy, which the unlocked
build completes), updates `vendor.json`, the README's pin table and pycodex's SDK
`client_version`, and names any conflicted file to fix by hand. Then update SDK dependency bounds
if required and reinstall TaskSolver in the consuming workspace. The SDK and CLI must remain on
the same upstream snapshot.

## Build + run
Built from source as a **gnu-dynamic** ELF (NOT the static-musl release artifact — it must embed
the pixi libpython) by **`pixi install`** (setup.py's build_py, after the standalone wirecap bridge) →
`vendor/codex-rs/target/release/codex`, then bundled into the wheel at `pycodex/vendor/codex` and
resolved from the package or its source checkout. The build is **required, with no skip/opt-out** (a wheel without codex can't
run the `codex` backend). Needs `rust`, `clang`/`libclang`, `openssl`, `libcap` (pixi host-deps).
Auth: `OPENAI_API_KEY` or `codex login`. Then:

    from pycodex import ask_sdk
    r = ask_sdk("What is 2+2?")        # SDK answer plus native capture accessors

After changing Python wrappers or vendored sources, refresh installed code and
artifacts with `pixi reinstall --locked tasksolver` in the consuming workspace.
Omit `--locked` when dependency changes require an updated lockfile. Do not
install a separate `openai-codex` or `openai-codex-cli-bin` distribution into
the same environment; TaskSolver supplies both SDK source and runtime.

Cargo's source cache defaults to `$HOME/.cargo` when `CARGO_HOME` is unset. Fresh conda
build work directories receive a temporary `HOME`, so `setup.py` defaults `CARGO_HOME`
to `<checkout>/.pixi/cargo-home` when `CONDA_BUILD=1` (an explicit `CARGO_HOME` takes
precedence), retaining downloaded crate sources (including V8) alongside compiled
artifacts in `vendor/codex-rs/target`. Build time depends on which downloads and
compilation steps are needed.

## Official Python SDK

`ask_sdk()` and `SDKSession` use the [official Codex Python SDK](https://learn.chatgpt.com/docs/codex-sdk)
to drive `codex app-server` over JSON-RPC. `CodexModel` and TaskSolver's Codex model
aliases use this SDK by default. The SDK shares the linked runtime and
wire capture. The low-level `ask()` and `Session` retain their exec/PTY behavior:

```python
from pycodex import ask_sdk, SDKSession, CodexModel
from openai_codex import LocalImageInput, TextInput

reply = ask_sdk("Describe this project", workspace="/path/to/repo")
print(reply.text, reply.session_id, reply.usage)

with SDKSession(workspace="/path/to/repo", session_id=reply.session_id) as session:
    followup = session.ask([
        TextInput(text="Describe this image in the context of the project."),
        LocalImageInput(path="/absolute/path/image.png"),
    ])
    structured = session.ask(
        "Return the project name",
        output_schema={"type": "object", "properties": {"name": {"type": "string"}},
                       "required": ["name"], "additionalProperties": False},
    )

# TaskSolver parsing, retry and metadata handling:
model = CodexModel(task=my_task, workspace="/path/to/repo")
# Exec/PTY transport:
exec_model = CodexModel(task=my_task, transport="exec", workspace="/path/to/repo")
```

The SDK adapter authenticates a supplied or inherited `OPENAI_API_KEY` through the SDK's
`login_api_key` method before starting or resuming a thread, using Codex's process-local
in-memory credential store. It does not replace existing disk or keyring credentials.
Without an API key, it uses the selected `CODEX_HOME`'s existing login.

The SDK accepts typed multimodal inputs and `Thread.run` options such as `output_schema`
and `effort`. `ask_sdk(..., turn_options={...})` forwards those options for a one-shot call.
`CodexModel(..., sdk_options={...})` forwards SDK session settings and one-shot `turn_options`.
`Agent(..., vision_model="codex")` and `vision_model="codex-sdk"` both select the SDK backend.
TaskSolver image payloads are forwarded as native SDK `LocalImageInput` values; task parsing,
parse retries, the four-value return tuple and response metadata attachment are preserved.

`CodexSDKResponse` preserves `CodexResponse`'s text, session ID, capture, request, model and
usage accessors and adds the official `sdk_result` (`TurnResult`). Answers come from the SDK's
final assistant message; request and usage data prefer native capture. If capture is disabled
with `capture=False`, usage falls back to the SDK's reported last usage; request/model remain
unknown without captured model telemetry. SDK reasoning items are available as
`explicit_reasoning_output` and in TaskSolver's response metadata.

Each session has its own capture file. `codex_home=`, `workspace=`, `mcp_servers=`,
`extra_env=`, `codex_bin=`, and `capture=<path>` work with the linked runtime;
`config_overrides` accepts TOML `key=value` strings. MCP commands use the same `PYTHONHOME`
unwrap as the exec client. `session_id=` resumes that exact thread, while
`continue_latest=True` selects the newest stored thread for the workspace and fails when
none exists. Thread startup defaults to read-only sandboxing and denied escalations;
`thread_options` accepts the official SDK's `Sandbox` and `ApprovalMode` enum values.

`timeout` bounds initialization and each `SDKSession.ask` turn, including blocked
prompt writes. A timed-out `ask` returns `timed_out=True`, closes the session and
reaps its process group, including MCP/tool children.
`CodexModel` converts this response into `TimeoutError` before task parsing.
Failed or interrupted turns raise; they are not successful answers. Closing normally lets
app-server drain native capture before cleaning up. Persistent sessions briefly wait for the
asynchronous native recorder after each SDK result; the full capture file remains available.
Concurrent turns on one session are rejected. Closing during an active turn interrupts it;
a closed session must be replaced, using its `session_id` to resume if needed.

For advanced controls, `session.client` and `session.thread` expose the official SDK objects:
`session.thread.turn(prompt).stream()`, steering, interruption and other thread operations.
These direct SDK calls do **not** inherit the wrapper's per-call timeout. Keep them inside
the session context manager so the runtime and its descendants are closed reliably.

### Chat mode

`CodexModel(chat=True)` (SDK transport only; or `Agent(..., chat=True)`) runs each call as a
plain Responses turn: an ephemeral thread whose base instructions are empty (or
`system_prompt=`), `CHAT_CONFIG` overrides (tool features, web search, request-user-input,
permission/apps/collaboration/environment instructions, AGENTS.md, skills, memories and
reasoning summaries all off), `CODEX_EXEC_SERVER_URL=none` (no execution environment — the one
switch that removes shell, `apply_patch` and `view_image`, which the model catalog enables
regardless of features), every MCP server of `$CODEX_HOME/config.toml` disabled, images as
`ImageInput` data URLs in the Question's order, reasoning `effort="none"` unless set, and
capture off (`sdk_options={"capture": True}` keeps it). The captured request then has
`tools: []`, the given instructions and a single user message. A turn whose items include a
command, file change, tool or web call raises `tasksolver.cli_backend.ChatModeViolation`.

## Exec and PTY compatibility transport
> Multi-turn `pycodex.Session` rides the shared `wirecap.runtime.session`
> base (`ask_turn` + `WireSession`) — see `wirecap/runtime/session.py` and
> `test_scripts/test_wire_session.py`; only process construction and the
> `CodexResponse` shape live here. Turn 1 rides the argv, and the TUI submits it itself;
> each follow-up goes into the composer as one bracketed paste with the submitting CR
> after it (`CodexProcess._PASTE_SUBMIT`). The composer's paste-burst fallback
> (`tui/src/bottom_pane/paste_burst.rs`) would take a typed-out follow-up's CR for a
> newline, so it would never submit. A paste over 1,000 characters shows as a
> `[Pasted Content N chars]` placeholder, which the composer expands on submit.
> `test_codex_sdk_native.py` drives three turns through the real TUI against a mock
> Responses server.

The low-level `pycodex.ask` and `pycodex.Session` drive codex through the **same wirecap mp-child machinery as agy** (the shared
`wirecap.runtime.process.WirePopen`/`WireProcess` base + `wirecap.decode.mp_child`): `ask()` launches
`codex exec` as a `multiprocessing.spawn` child over a boot pipe, and the compiled-in bridge's
`mp_child` streams decoded `codex_turn`s home over a result `SimpleQueue`. codex runs under the
same PTY flavour as agy (`CodexPopen` on `wirecap.runtime.pty`), but its death sentinel is
`os.pidfd_open` rather than the master — codex spawns tool grandchildren that inherit the pty
slave, so the master can outlive codex itself (EOF+reap where pidfd is unavailable). The durable
`WIRE_CAPTURE` JSONL stays **authoritative** for the returned turns — the live stream is a parity
bonus surfaced as `CodexResponse.n_streamed`.

`ask()` also supports the harness-shaped controls: `codex_home=` scopes codex's whole store
(auth/sessions/rollouts — the env is set for the run AND the post-run store reads use it);
`session_id=`/`continue_latest=` are the non-interactive resume (`codex exec resume` — codex
silently starts a NEW thread when an id does not resolve, so check the store-read
`CodexResponse.session_id`); `prompt_via_stdin=True` delivers the prompt on fd 0 (`codex exec -`,
an unlinked temp file — no quoting/ARG_MAX limits, nothing echoed into the transcript);
`capture=` accepts a path to keep the capture JSONL out of the workspace; `mcp_servers=` renders
`-c mcp_servers.<name>=…` flags via `pycodex.mcp_flags`, wrapping every server command
`/usr/bin/env -u PYTHONHOME` (codex inherits the launcher's `PYTHONHOME` and hands it to the MCP
servers it spawns, which breaks `uv run` venv interpreters — the same policy as
`pyagy.write_mcp_servers`). A run that hits the drain deadline returns with
`CodexResponse.timed_out=True` (codex and its whole process group are reaped by `close()`).

The session readers support both ordinary rollout filenames and the replacement rollouts
created by reverting a thread in Codex 0.157.0:
`rollout-<timestamp>-<thread_id>[_<rollout_id>].jsonl`. Resume always uses the stable
**thread ID**; the replacement rollout ID and a fork's root `session_id` are not aliases for
that thread. History selects its newest rollout, with `session_meta.payload.id` as the
metadata fallback for renamed files. Legacy metadata containing only `session_id` still works.
`pycodex.list_sessions(home=..., cwd=...)` enumerates stored threads from disk.

## ACP v1 driver (`pycodex.CodexACPDriver` / `ACPClient`)

`pycodex.CodexACPDriver` (`pycodex.ACPClient`, `CodexModel.acp_client()` / `.acp_session()`) maps Codex's `app-server` JSON-RPC 2.0 protocol onto TaskSolver's ACP v1 + superset interface:

- Translates `item/agentMessage/delta`, `item/reasoning/{textDelta,summaryTextDelta}`, `item/started` and `item/completed` (`CommandExecutionThreadItem`, `FileChangeThreadItem`, `McpToolCallThreadItem`, `WebSearchThreadItem`), `turn/plan/updated`, and `thread/tokenUsage/updated` into live ACP `SessionUpdate` events while recording authoritative `codex_turn` events in `WIRE_CAPTURE`.
- Routes reverse-RPC `item/{commandExecution,fileChange,permissions}/requestApproval` to ACP `session/request_permission` and `item/tool/requestUserInput` / `mcpServer/elicitation/request` to `elicitation/create`.
- Supports `session/{new,load,resume,list,fork,delete,set_mode,set_model,set_config_option,cancel}` (`turn/interrupt`) plus mid-turn `sess.steer(...)` (`turn/steer`).

## Verification

Run the wrapper's offline checks from the TaskSolver root:

```bash
pixi run python test_scripts/test_acp.py
pixi run python test_scripts/test_codex_argv.py
pixi run python test_scripts/test_codex_process.py
pixi run python test_scripts/test_responses_decode.py
pixi run python test_scripts/test_wire_session.py
pixi run python test_scripts/test_codex_sdk.py
pixi run python test_scripts/test_codex_sdk_native.py
pixi run python test_scripts/test_chat_mode.py
```

These cover request arguments, MCP configuration, scoped and reverted session stores,
response decoding, timeout/process cleanup, and the shared persistent-session loop.
These checks do not establish authenticated service compatibility. To check that separately
after building and authenticating, run `pixi run python test_scripts/test_codex.py`; inspect
its output because missing artifacts or authentication cause it to skip.

The SDK protocol test uses a local stand-in app-server to verify typed input, structured
output options, resumable threads, capture, startup/turn/blocked-write deadlines,
concurrent close and error propagation. The native SDK smoke runs the bundled
Codex against an isolated localhost Responses fixture, verifies
wire capture and continued thread context, and uses a temporary empty `CODEX_HOME`.
