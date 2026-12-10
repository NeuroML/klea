# FastMCP task API: investigation note

Status: investigation only, **not adopted**. Nothing in this document is
implemented; it records what the MCP task API is, whether Klea can use it on
its current dependency pin, and why `client.cancel` stays the cancellation
mechanism for now. Indexed from `devdocs/backlog.md`.

Related: the fastmcp 4 migration is complete.  The requirement is
`fastmcp>=4` (pinned in `utils_pkg/setup.cfg`; installed fastmcp 4.2.8 /
`mcp` 2.3.0), the MCP metadata fields are snake_case, tool-call cancellation
is left to the MCP SDK client's courtesy `notifications/cancelled`, and no
`langchain-mcp-adapters` dependency remains.

## 1. Scope and status

- This is a design/investigation note, not an ADR and not a plan of record.
- The task API was evaluated against the pinned stack: fastmcp 4.2.7,
mcp 2.3.0, mcp-types 2.3.0, Python 3.14.
- Verdict: **not available** in the pinned stack and **not needed** for the
current tool catalogue. See sections 4 and 6.
- Revisit only if the triggers in section 8 fire.

## 2. What the task API is

The task API is the `io.modelcontextprotocol/tasks` extension (SEP-2663). It
lets an MCP server hand a long-running tool call back to the client as a
*pollable task* instead of a single blocking response.

Server side:

- Install the optional extra: `fastmcp[tasks]`.
- Register the extension on the server: `mcp.add_extension(TasksExtension())`.
- Mark async tools as task-capable, either with `task=True` or with a
  `TaskConfig` carrying a `mode` of `optional` / `required` / `forbidden`
  (plus a `poll_interval`).

Client side:

- A plain `call_tool` polls transparently and still returns the final result.
- `call_tool_task` returns a `ToolTask` handle exposing `status()`,
  `wait()`, `result()` and `cancel()`.

Runtime and protocol constraints:

- The backend is Docket. The default in-memory URL (`memory://`) is
  ephemeral and single-process; Redis is required for persistence or for
  multiple worker processes.
- The extension is available only on the modern `2026-07-28` protocol era.
- Task cancellation is **cooperative**: the task has to observe the cancel
  request and stop itself. It is not a hard kill of a running tool body.

## 3. What Klea does today

Klea does not use the task API. Cancellation is driven client-side from
`utils_pkg/klea_utils/mcp/dispatch.py`:

- `_CALL_ID_SEQ` (line ~62) and the `_sent_call_ids` ContextVar (lines
  ~67-72) hold the JSON-RPC ids of the `tools/call` requests sent by the
  current call, so parallel calls on one client each see only their own id.
- `_record_call_ids` (lines ~327-379) wraps
  `session._dispatcher.send_raw_request` and injects
  `CallOptions['request_id']` with a Klea-minted `klea-call-<n>` id (lines
  ~348-361). Both that minted-id path and its read-only `send_request` fallback
  (keyed off `getattr(session, '_request_id', None)`, line ~369, for
  sessionless fakes) have since been removed: Klea no longer records request
  ids or calls `client.cancel`.
- Cancellation is left to the MCP SDK client, which sends the courtesy
  `notifications/cancelled` itself when a tool call is abandoned (its
  dispatcher's `cancel_on_abandon` defaults to on for both the timeout and the
  caller-cancellation paths, verified against `mcp` 2.3.0).
- `_call_tool` (lines ~403-439) no longer sends a cancel of its own: the SDK's
  courtesy cancel carries the reason `caller cancelled` for a stopped run and
  `timed out after ...` for a timeout, and the 900 s
  `tool_call_timeout_seconds` backstop is unchanged.
- `DEFAULT_TOOL_CALL_TIMEOUT_SECONDS` (900 s, lines ~53-57) is the wall-clock
  backstop, overridable through `KLEA_TOOL_CALL_TIMEOUT` and read by
  `tool_call_timeout_seconds` (see lines ~550 and ~753-758), so the cancel
  and shutdown paths stay decoupled from the caller.

The wire behaviour is standard MCP: a `tools/call` request with an id, then a
`notifications/cancelled` for that id. Klea relies on the server observing the
notification, i.e. Klea already assumes cooperative cancellation.

## 4. Availability probe verdict

Probe under fastmcp 4.2.7, mcp 2.3.0, mcp-types 2.3.0, Python 3.14:

- `fastmcp_tasks` is **absent**: `import fastmcp_tasks` raises
  `ModuleNotFoundError`, as do the imports of `TasksExtension`,
  `call_tool_task` and `fastmcp_tasks.dependencies`.
- `from fastmcp.utilities.tasks import TaskConfig` imports, but the object is
  **inert** on this stack: there is no wired task runtime behind it.
- `Client.call_tool` exposes **no `task` parameter**, so a client cannot ask
  for task semantics.
- Over stdio the server negotiates the modern `2026-07-28` protocol era, yet
  the bundled server advertises **no tasks capability**:
  `utils_pkg/klea_utils/mcp/server/bundled.py` only builds `FastMCP(...)` and
  calls `register_tools(...)`, with no `add_extension(TasksExtension())`.

## 5. Advantages (if adopted)

- Long tool calls become pollable instead of occupying one request/one
  connection for the whole duration.
- Reconnect-friendly: a client can `wait()`/`status()` instead of losing the
  result when a connection drops.
- Progress and mid-task cancellation become first-class on the protocol.
- Decouples the tool body from the dispatch timeout when persistence (Redis)
  is in play.

## 6. Blockers

Each blocker is tied to the evidence in section 4 or to the code in section 3.

- **Not installed / not importable.** `fastmcp_tasks` raises
  `ModuleNotFoundError`, so `TasksExtension` and `call_tool_task` cannot be
  imported at all.
- **No client entry point.** `Client.call_tool` has no `task` parameter, so
  even a task-enabled server would not be driven through task semantics by
  Klea today.
- **No server capability.** `bundled.py` builds a plain `FastMCP(...)` and
  registers tools; there is no `add_extension(TasksExtension())`, so the
  bundled server does not advertise tasks.
- **Backend mismatch.** Docket's default `memory://` is ephemeral and
  single-process. Klea's server is already one process per TUI session
  (`SessionMCPClients`), so in-memory tasks add nothing over the in-process
  session; persistence or multi-worker would need Redis, a new dependency and
  operational surface.
- **Protocol era gate.** Tasks exist only on the modern `2026-07-28` era; the
  migration plan still pins `mode="auto"`, so task behaviour cannot be assumed
  across all sessions.
- **Cooperative cancellation only.** A running tool that ignores the cancel
  notification survives, exactly like today's `notifications/cancelled`; the
  MCP SDK client's courtesy cancel and the 900 s `tool_call_timeout_seconds`
  backstop still have to exist, so the task API does not remove the code it
  would supposedly replace.
- **No long-running tool to host it.** The current bundled catalogue is
  short-lived filesystem/web tools; none needs task semantics.

## 7. Recommendation

- **Leave cancellation to the MCP SDK client.** On `mcp` 2.3.0 the dispatcher's
  `cancel_on_abandon` (default on) sends the courtesy `notifications/cancelled`
  on the standard `tools/call` / `notifications/cancelled` path when a call is
  abandoned by a timeout or a caller cancellation, verified by the cancel tests in
  `utils_pkg/tests/test_mcp_dispatch.py`.
- Adopt a **hybrid only if** a genuinely long-running tool is added
  (minutes to hours, connection-drop survival matters). In that case
  task-enable that one tool (`fastmcp[tasks]`, `TasksExtension`,
  `TaskConfig(mode="optional")`) and leave every other tool on the existing
  dispatch path, rather than switching the whole server.
- Do not add the `tasks` extra or a Docket backend ahead of that trigger.

## 8. Revisit triggers

- `fastmcp[tasks]` / `fastmcp_tasks` ships and `TasksExtension` and
  `call_tool_task` import cleanly on the then-pinned fastmcp/mcp versions.
- A Klea tool legitimately runs for minutes to hours (long simulation,
  training, batch retrieval) and must survive a dropped connection.
- A multi-worker deployment is chosen, making a Redis-backed Docket worth its
  operational cost.
- `Client.call_tool` gains a stable `task` parameter and the bundled server
  advertises the tasks capability.
