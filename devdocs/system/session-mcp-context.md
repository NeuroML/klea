# Runtime client MCP context

How a chat's bundled MCP server gets the environment of the frontend that is
driving it.  This is runtime context, not session state: it is sent with each
query and is never stored in the checkpoint or session database.

See ADR-0055 and ADR-0023 (one backend per storage root).

## Data flow

```mermaid
sequenceDiagram
    participant TUI as TUI process
    participant API as Backend API
    participant Core as chat_core
    participant Node as ToolsCallerNode
    participant Pool as SessionMCPClients
    participant Graph as BaseLangGraph
    participant MCP as mcp.server.bundled

    TUI->>TUI: build ClientContext(cwd, os.environ, sys.executable)
    TUI->>API: POST /query/stream + client_context
    API->>API: ChatPayload validation
    API->>Core: run_query/stream_response(client_context)
    Core->>Core: validate (loopback only, local paths)
    Core->>Node: KleaRunContext.client_context
    Node->>Pool: get(thread_id, client_context)
    alt fingerprint unchanged
        Pool-->>Node: pooled fastmcp.Client
    else first use or context changed
        Pool->>Graph: new_mcp_client(client_context)
        Graph->>Graph: rebuild bundled spawn config only
        Pool-->>Node: new fastmcp.Client
    end
    Node->>MCP: dispatch tool calls in the client
```

## Wire shape

The TUI merges this into the existing request-extra channel:

```json
{
  "query": "list the files",
  "chat_id": "calm-river",
  "user_id": "...",
  "client_context": {
    "cwd": "/home/user/project",
    "interpreter": "/home/user/project/.venv/bin/python",
    "env": {
      "VIRTUAL_ENV": "/home/user/project/.venv",
      "PROJECT_ENV": "dev"
    },
    "stores_config": "/home/user/project/stores.json",
    "disabled_stores": ["docs/wiki", "papers/archive"]
  }
}
```

`stores_config` names the stores JSON the bundled tool server searches for this
run (`klea/stores-config-path/v1`), and `disabled_stores` the canonical
`<domain>/<store>` identifiers left out of retrieval
(`klea/stores-disabled/v1`; omitted when empty).  Both travel in the per-call
MCP request metadata.

## TUI builder

`utils_pkg/klea_utils/ui/cli.py:_build_client_context`:

* defaults: `os.getcwd()`, the whole `os.environ`, and `sys.executable`;
* `--cwd PATH`, repeatable `--env KEY=VALUE` (later wins), and
  `--interpreter PATH` override the defaults;
* `--no-client-context` disables forwarding;
* a non-loopback server URL disables forwarding with a note: a remote backend
  cannot use the client's paths or interpreter, and remote work should use a
  backend on that machine (or the TUI over SSH).

The context is attached to every stream call, so a retry or HITL resume after
a failure uses the current TUI environment.

## Web sessions

The NiceGUI web client sends no `client_context`: its request extras carry
only mode/access fields.  `chat_core` therefore passes `None`, and
`SessionMCPClients.get(session_id, None)` creates (or reuses) a client from the
backend's base `mcp_config`: the backend process's cwd, environment, and
interpreter.  The per-session process isolation still applies, but every web
chat sees the same backend environment.

The session `project_root` is independent of this: an explicit `/cwd` still
controls relative-path resolution, the permission boundary, and discovery for
that chat.  It does not change the tool process's environment or interpreter.

If a chat alternates between a TUI and the web UI, the fingerprint changes
(`ClientContext` vs `None`) and the tool server respawns for the frontend that
is currently running.  A deployment that needs a different web tool
environment must run a separate backend from that environment; relocation with
`KLEA_AGENT_HOME` moves data only.

## Server validation

`klea_utils.client_context.validate_client_context`:

* loopback peer only (`request.client.host`), else `ClientContextError` with
  HTTP 403;
* `cwd` absolute, existing, a directory, readable/executable; symlinks are
  resolved;
* `interpreter` absolute, existing, executable; the path is preserved
  (a venv's `bin/python` is a symlink, and resolving it would leave the venv);
* `env` at most 256 variables and 64 KiB serialised; names non-empty and
  without `=`/NUL; values without NUL; malformed input is HTTP 400;
* `stores_config` absolute (a relative value resolves against `cwd`), an
  existing regular file; `disabled_stores` structurally checked (at most 256
  non-empty `<domain>/<store>` entries, 64 KiB serialised) and re-validated
  against the resolved stores configuration before anything is filtered;
* rejected rather than trimmed, so a frontend never believes isolation is
  active when it is not.

`chat_core` puts the validated model in `KleaRunContext.client_context`
(`model_dump()`), never in `extra_state`.  Debug logging reduces it to
`cwd`/`interpreter`/env-key count; environment values are never logged.

## Spawn and pooling

`BaseLangGraph.new_mcp_client(client_context)`:

* rebuilds only the `bundled` entry with
  `spawn.bundled_server_config(env=..., cwd=..., interpreter=...)`;
* external MCP servers keep their configured command/URL;
* the spawn helper strips `VIRTUAL_ENV`/`PYTHONHOME`/`PYTHONPATH` from the
  inherited environment and then merges the client's environment on top, so
  the client's values win.

`SessionMCPClients.get(session_id, client_context)` stores a stable
fingerprint (cwd + interpreter + sorted env).  A matching fingerprint reuses
the pooled client; a mismatch closes it and creates a new one.  A different
`stores_config` changes the fingerprint, while `disabled_stores` is excluded
from it: toggling a store changes only the per-call metadata and never
respawns the server.  Pool logs include the cwd, interpreter, env-key count,
and a short fingerprint, never environment values.

## Project root fallback

When `BaseGraphSchema.project_root` is empty:

* `ToolsCallerNode` uses `client_context.cwd` for relative-path resolution and
  as the permission boundary;
* `InitGraphState` reads `AGENTS.md`/`CLAUDE.md` from it;
* the agent TUI's project-root row displays it.

An explicit `/cwd` always wins.  The fallback is not written back to state, so
relaunching the TUI in another directory is followed on the next turn.

## Failure modes

| Symptom | Cause | Behaviour |
|---------|-------|-----------|
| 403 `client context is only accepted from loopback peers` | Context sent to a remote backend | TUI normally skips; a hand-built request is rejected |
| 400 `client context cwd ...` | Stale/relative/missing client path | Request rejected before the graph runs |
| Spawn failure after a TUI relaunch | Interpreter path missing on the backend host | Tool call fails; a new chat/TUI with a valid context recovers |
| Tool server respawns between turns | Two TUIs with different contexts drive the same chat | Expected: the runtime environment follows the current frontend |

## Code and tests

* `utils_pkg/klea_utils/client_context.py` -- model, validation, fingerprint.
* `utils_pkg/klea_utils/api/chat_core.py` -- request boundary and runtime
  context.
* `utils_pkg/klea_utils/mcp/session_pool.py` -- fingerprint respawn.
* `utils_pkg/klea_utils/graph/base.py` -- bundled-only spawn rebuild.
* `utils_pkg/klea_utils/nodes/tools_caller.py` -- runtime read and project-root
  fallback.
* Tests: `test_client_context.py`, `test_mcp_session_pool.py`,
  `test_bundled_config.py`, `test_chat_core.py`, `test_nodes_tools_caller.py`,
  `test_client_cli.py`, `tests/ui/tui/test_app.py`, and the agent
  `test_init_graph.py`/`test_tui_project_root_ui.py`.
