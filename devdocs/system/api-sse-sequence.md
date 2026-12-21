# API / SSE interaction sequences: RAG and agent chat flows

Status: architecture documentation.  Reflects the monorepo at the time of
writing.  This is the C4 *dynamic* view (runtime interaction) that pairs with
the static C4 views in the sibling files.  The chat request lifecycle is shown
per app because the two apps share the transport but differ in their contract
and lifecycle: RAG is a fire-and-answer pipeline, while the agent adds
human-in-the-loop interrupts, failure resume, and a session-context
projection.

See also: `streams.md` (the event catalogue this view sequences),
`c4-container.md` (Level 2), `c4-component-rag.md` and
`c4-component-agent.md` (Level 3 static views).

## Scope

The diagrams show the ordered HTTP and Server-Sent Events (SSE) exchange
between a client UI and a Klea FastAPI app, plus the app-side components each
step reaches.  Mermaid `sequenceDiagram` is used (the C4 dynamic notation in
docs-as-code form; renders on GitHub).  These are documentation of the
*intended* flow, not telemetry: for live wire traffic use the browser Network
panel or distributed tracing.

Every app is assembled by `make_app` (`klea_utils/api/app.py`) from the shared
routers (`health`, `sessions`, `messages`, `events`, `context`, `models`,
`credentials`) plus the app's own chat router
(`klea_utils/api/chat_core.py` plumbing).  The app port differs (`klea_rag`
:8005, `klea_agent` :8006) but the paths below are identical across apps.

## Shared framing (both apps)

The bootstrap reads are identical for RAG and the agent; the streaming path
shares the framing in `chat_core.stream_response` (single-flight per thread,
SSE framing, error frames) and `BaseLangGraph.run_graph_astream_events`
(emission).  What differs is the request body and the event/lifecycle branches,
shown per app below.

Each turn is one independent `POST /query/stream` that returns a single SSE
stream.  That stream is long-lived for the turn (graph supersteps stream frames
as they happen) and ends at a terminal `complete` or `error` -- or at
`interrupt`, which pauses the run and ends the response with no `complete`.
There is no persistent API connection between turns: an interrupt answer, a
`resume`, and a cancel are each separate requests, and conversation continuity
comes from the server-side checkpoint thread (`thread_id` via
`chat_common.thread_id_for`) plus the session store, not from the socket.

```mermaid
sequenceDiagram
    autonumber
    participant UI as UI
    participant API as FastAPI app
    participant Core as chat_core
    participant Reg as ActiveRunRegistry
    participant Graph as BaseLangGraph
    participant Store as SessionStore

    Note over UI,Store: Bootstrap (once per page load)
    UI->>API: GET /health/ready
    API-->>UI: 200 ready
    UI->>API: GET /chat/{user_id}
    API-->>UI: chat list
    UI->>API: GET /chat/{user_id}/{chat_id}/messages
    API-->>UI: message history
    UI->>API: GET /chat/{user_id}/{chat_id}/events
    API-->>UI: stored UI events (pane hydration)
    UI->>API: GET /chat/{user_id}/{chat_id}/context
    API-->>UI: session context + usage projection
    UI->>API: GET /chat/{user_id}/{chat_id}/models/active
    API-->>UI: resolved model per role

    Note over UI,Store: Streaming turn (shared framing)
    UI->>API: POST /query/stream with request body
    API->>Core: stream_response(...)
    Core->>Core: validate action against checkpoint state
    Core->>Store: create chat and persist user turn
    Core->>Reg: ensure thread free (single-flight)
    Core-->>UI: 200 text/event-stream
    Core->>Graph: run_graph_astream_events(input, thread_id, context)
    loop graph supersteps
        Graph-->>Core: progress / inspect / state / tool / notice / context
        Core-->>UI: data: JSON event
        Core-->>UI: data: ping (only while a node runs >15s with no event)
    end
    alt success
        Core->>Store: persist assistant turn
        Core-->>UI: data: complete
    else failure
        Core-->>UI: data: error (resumable hint)
    end
    Core->>Reg: clear thread
```

Notes:

* `GET /chat/{user_id}` includes each chat's first user query as a bounded
  `preview`, so session pickers/tooltips can identify a chat without fetching
  its full message history.
* The list response also carries an `active` flag per chat, computed from the
  process-wide run registry for the chat's thread, and an `open_elsewhere`
  flag, computed from the chat-presence registry.  Both clients mark a chat
  running in another session: the web chat list shows the active-elsewhere
  icon and the tooltip " - active in another session", and the TUI picker
  shows an `[active]` marker.  A chat merely open in another client session is
  marked separately: the web chat list shows the open-elsewhere icon and the
  tooltip " - open in another session", and the TUI picker shows an `[in use]`
  marker.
* Chat presence (`ChatPresenceRegistry`, app state) tracks which frontend
  client currently has each chat thread open, keyed by the same thread id as
  the run registry.  The client identity travels in the optional
  `X-Klea-Client-Id` request header (absent/empty means an anonymous caller
  that registers nothing and treats any holder as elsewhere):
  - `PUT /chat/{user_id}/presence` with body `{"chat_id": "<chat_id>"}` and the
    header atomically marks that client's one open chat (moving it off the
    client's previous chat) and returns `{"status": "ok"}`.  A repeated `PUT`
    of the same chat is the heartbeat.
  - `DELETE /chat/{user_id}/presence` with the header clears the client's open
    chat and returns `{"status": "ok"}` (idempotent).
  - Presence entries expire 30 s after their last `PUT` (monotonic timestamp,
    pruned lazily on every read/write); each frontend refreshes its open
    chat's entry with a 10 s heartbeat, so two missed beats are tolerated and
    a crashed client's chat unblocks within 30 s.  No synchronous release is
    required for correctness.
  - `open_elsewhere` is true when the chat's thread has a live holder whose
    client id differs from the requesting client's id (any holder when the
    request carries no header).
* `DELETE /chat/{user_id}/{chat_id}` is refused with `409` in two cases, in
  this order after the 404 check: while the chat has an active run
  (`Chat has an active run; stop it before deleting.`), and while the chat is
  open in another client session (`Chat is open in another session; close it
  there before deleting.`).  Deleting the chat from the client that has it
  open is allowed.  Both clients update their local store only after the
  server accepts the delete, and surface the refusal instead of dropping the
  chat.
* A successful single-chat delete clears that thread's presence entry, and
  `DELETE /chat/{user_id}` clears presence for every one of the user's chat
  threads alongside the checkpoint purge.
* The user turn is persisted when the run starts; the assistant turn on
  `complete` (or the interrupt question on pause), so a failed run stays
  visible and retryable.
* `POST /query/cancel` is a separate, idempotent request (always 204) that
  reaches the registered asyncio task via `ActiveRunRegistry.cancel`; the
  graph leaves a resumable checkpoint.
* A run stopped (or disconnected) during a tool round does not stop the tools
  already sent to the MCP server (#254).  The `event_stream` `finally` stores a
  `tool` row (`is_error=True`) per call that was still running, with the call
  line and a note to terminate it manually; the calls come from the last
  tool-round `state` event (`details.running_calls`).  A run that reaches
  `complete` stores none.
* `chat_core.stream_response` injects a periodic `ping` frame whenever no graph
  event arrives for `HEARTBEAT_INTERVAL_SECONDS` (15 s), so a long-running node
  (e.g. `run_command`) does not let the client's idle read timeout (300 s) or a
  proxy drop the SSE stream.  Clients ignore `ping`; see `streams.md`.
* Every graph event also carries the additive identity fields `node_id`,
  `run_id` and - when the envelope supplies it - `step`, stamped by
  `run_graph_astream_events` on the node-scoped events, while `context` and
  `complete` carry `run_id` only.  They are optional for consumers, which may
  ignore them, and never replace the display `node` label; see `streams.md`
  ("Event identity and attempt metadata").
* `client_context` is optional.  The TUI sends it; the web UI omits it, so web
  chats use the backend's cwd/environment/interpreter for bundled tools
  (ADR-0055).  `/cwd` remains a per-chat path root for both frontends.
* `options` is an optional top-level mapping on the chat request (ADR-0066).
  It is validated payload-side against the app's option table by the shared
  `klea_utils.api.options.apply_options` engine, so an unknown key or a value
  the option rejects is a pydantic 422 with its `loc` at
  `["body", "options"]` instead of a silently dropped key.  A valid option
  maps onto the graph's `extra_state` through its table entry: on the agent
  `mode` -> `mode.requested` and `access_level` -> `access_level`, and an
  `options` entry overrides the equivalent `mode`/`access_level` field.  A
  non-empty `options` mapping cannot be combined with `resume`,
  `interrupt_response` or `interrupt_cancel` (422 from the model-level
  validator); an empty `{}` counts as absent.

## RAG lifecycle (`klea_rag`)

RAG's `ChatPayload` is `{query, chat_id, user_id}` plus an optional
`client_context`, which carries the TUI's cwd/env/interpreter for the bundled
tool server (ADR-0055).  It has no `resume` /
`interrupt_response` / `interrupt_cancel` fields and no `context_snapshot`
override, so no `context` event is produced.  The one
terminal is `complete`; failures surface as `error`.  Graph node labels match
`rag_pkg/example-configs/rag-lang-graph.mmd`.

```mermaid
sequenceDiagram
    autonumber
    participant UI as UI
    participant API as klea_rag chat router
    participant Core as chat_core.stream_response
    participant Graph as RAG graph
    participant LLM as LLM provider
    participant VS as Vector / BM25 stores
    participant MCP as MCP servers

    UI->>API: POST /query/stream {query, chat_id, user_id}
    API->>Core: stream_response(query=...)
    Core-->>UI: 200 text/event-stream
    Core->>Graph: astream_events(query)
    Graph-->>Core: Initializing
    Graph-->>Core: Checking safety
    alt safe
        Graph-->>Core: Classifying question
        alt domain_query
            Graph-->>Core: Splitting
            Graph-->>Core: Generating search
            Graph->>LLM: generate retrieval queries
            Graph-->>Core: Selecting tools
            Graph->>MCP: dispatch selected tools
            Graph->>VS: retrieve documents / BM25
            Graph-->>Core: Retrieving information
            Graph->>LLM: generate answer
            Graph-->>Core: Generating answer
            Graph-->>Core: Evaluating answer
            Graph-->>Core: Routing evaluation
            opt fallback
                Graph-->>Core: Answering generally
            end
            Graph-->>Core: Preparing response
        else non_domain_query
            Graph-->>Core: Answering generally
        else non_domain_refuse
            Graph-->>Core: Refusing query
        end
    else unsafe
        Graph-->>Core: Declining query
    end
    Graph-->>Core: Summarizing history
    alt success
        Core-->>UI: data: complete
    else failure
        Core-->>UI: data: error
    end
```

Notes:

* No `interrupt` event is ever emitted; the loop branches are the RAG
  evaluator's routing, not pauses.
* `POST /query/cancel` is the only way to stop a run mid-flight.

## Agent lifecycle (`klea_agent`)

The agent's `ChatPayload` adds `resume`, `interrupt_response`, `interrupt_id`,
`interrupt_cancel`, `access_level`, optional `mode` (sent only when the client
explicitly requests one; omitting it keeps the checkpointed `Mode`), and the
optional `client_context` (cwd/env/interpreter for the bundled tool server;
ADR-0055).  It overrides `context_snapshot` (`klea_agent.py`), so the graph
emits a `context` event carrying mode, requested mode, assurance, note, and
effective access level (ADR-0032).  It has HITL nodes (`Awaiting review`, `Awaiting input`) whose
pause is delivered as an `interrupt` event (ADR-0046), and the shared
`ToolsCallerNode` pauses with `kind="permission"` when a tool call would touch
a path outside the project root (or a sensitive file inside it; ADR-0007).
Graph node labels match
`agent_pkg/example-configs/klea-agent-lang-graph.mmd`.

```mermaid
sequenceDiagram
    autonumber
    participant UI as UI
    participant API as klea_agent chat router
    participant Core as chat_core.stream_response
    participant Graph as Agent graph
    participant Store as SessionStore
    participant LLM as LLM provider
    participant MCP as MCP servers

    UI->>API: POST /query/stream {query, access_level?, client_context?, mode?}
    API->>Core: stream_response(extra_state={mode?, access_level?}, client_context)
    Core-->>UI: 200 text/event-stream
    Core->>Graph: astream_events
    Graph-->>Core: Initializing
    Graph-->>Core: Determining mode
    Graph-->>Core: context {mode, requested, assurance, access_level}
    Core-->>UI: data: context
    Graph-->>Core: Checking safety
    alt task
        Graph-->>Core: Deciding route (task)
        Graph-->>Core: Planning
        alt needs_input
            Graph-->>Core: Awaiting input (interrupt)
            Core->>Store: persist question
            Core-->>UI: data: interrupt
            Note over UI,Store: Run pauses. No complete event follows.
            UI->>API: POST /query/stream {interrupt_response, interrupt_id}
            API->>Core: stream_response(interrupt_response=...)
            Core->>Graph: Command(resume=answer)
            Graph-->>Core: resumes at Awaiting input
        else review
            Graph-->>Core: Awaiting review (interrupt)
            Core-->>UI: data: interrupt (review: plan approval or checkpoint)
            Note over UI,Store: If the run is paused, a new query is rejected with 409.
            UI->>API: POST /query/stream {interrupt_response: decision}
            API->>Core: stream_response(interrupt_response=...)
            Core->>Graph: Command(resume=decision)
            Graph-->>Core: resumes at Awaiting review
        else reasoning
            Graph-->>Core: Reasoning
            Graph-->>Core: Evaluating
        else tool
            Graph-->>Core: Binding tool calls
            Note over Graph,Core: Evaluator verdicts and reasoning conclusions also emit notice events for the chat transcript.
            alt path outside project / sensitive
                Graph-->>Core: Running tools (interrupt: permission)
                Core-->>UI: data: interrupt (path permission)
                Note over UI,Store: Run pauses for per-path allow / deny.
                UI->>API: POST /query/stream {interrupt_response: decisions}
                API->>Core: stream_response(interrupt_response=...)
                Core->>Graph: Command(resume=decisions)
                Graph-->>Core: resumes at Running tools
            end
            Graph->>MCP: dispatch selected tools
            Graph-->>Core: Running tools
            Graph-->>Core: Evaluating
        end
        Graph-->>Core: Composing answer
    else chat
        Graph-->>Core: Deciding route (chat)
    end
    Graph-->>Core: Preparing response
    Graph-->>Core: Summarizing history
    Core->>Store: persist assistant turn
    Core-->>UI: data: complete
```

Notes:

* **Mode request**: `mode` is an optional request carried in `extra_state`
  only when the client explicitly sends one; omitting it leaves the
  checkpointed `Mode` intact (it is not a request for general).
* **Answering an interrupt**: the follow-up `POST /query/stream` carries
  `interrupt_response` (and `interrupt_id`); `chat_core` validates it against
  the thread's paused state and resumes with `Command(resume=...)`.  A plain
  query while paused is rejected with 409.
* **Input ask payload**: an input interrupt carries `kind` and `questions`,
  each carrying the blocked step's `step_number`, its `summary` and its
  `question`; a plain needs-input ask carries no `sections`, while the
  budget-exhausted guidance ask carries the plan-history `sections`, as a
  review ask does.
  The resume payload is unchanged
  (`answers` / `action`).
* **Path permission**: a tool call that would touch a path outside the
  project root, or a sensitive file inside it, pauses with
  `kind="permission"`; the answer carries
  `decisions: [{key, decision}]` (`once` / `session` / `deny`).  The request
  payload carries the full `path`/`directory` keys plus bounded display and
  argument-context previews (`path_display`, `directory_display`,
  `raw_preview`, `argument_preview`).  The gate is
  the shared `ToolsCallerNode` + `dispatch_tool_calls` (ADR-0007); a deny
  yields a non-halting result and the run continues.
* **Cancelling an interrupt**: `interrupt_cancel: true` resumes with
  `{"action": "cancel"}` and routes to `Cancelled`, a terminal run (for a
  permission ask it denies every request instead).
* **Resuming a failed run**: `resume: true` re-invokes the graph with `None`
  input so the failed node re-runs from its checkpoint (no user turn written).
* **Stopping an active run**: `POST /query/cancel` (idempotent, 204) cancels
  the asyncio task; the checkpoint stays resumable.  Tool calls still running
  are recorded as `tool` rows with a note to terminate them manually.
* **Hydration**: the transcript comes from `/messages`
  (`user`/`assistant`/`tool`/`notice` rows); the inspection/status panes from `/events`
  (the stored `inspect`/`state` events plus a per-turn `query` marker,
  replayed through the shared reducer); and the session context plus the
  cumulative token totals from `/context`.  See `streams.md` ("Persistence
  and hydration") and the ADR-0032 update.

## Per-app deltas

| Aspect | `klea_rag` | `klea_agent` |
|--------|------------|--------------|
| Chat payload | `query`, `chat_id`, `user_id`, optional `client_context` | adds `resume`, `interrupt_response`, `interrupt_id`, `interrupt_cancel`, `mode`, `access_level`, optional `client_context` |
| Initial state extras | none | optional `mode.requested` (only when explicitly requested), optional `access_level` |
| `context` event | none (base `context_snapshot` returns `None`) | emits mode / assurance / note / access_level |
| HITL `interrupt` / resume | none | `Awaiting input`, `Awaiting review`, `permission` (path approval) |
| Failed-run resume | n/a | `resume: true` |
| Cancel | `POST /query/cancel` | `POST /query/cancel` |
| Shared plumbing | `chat_core.stream_response`, `sse.py`, `runs.py`, `make_app` | same |
| Graph export | `rag_pkg/example-configs/rag-lang-graph.mmd` | `agent_pkg/example-configs/klea-agent-lang-graph.mmd` |

## Pointers

* Transport and framing: `klea_utils/api/sse.py` (client),
  `klea_utils/api/chat_core.py` (server runners),
  `klea_utils/api/chat_common.py` (thread identity, cancel),
  `klea_utils/api/runs.py` (`ActiveRunRegistry`).
* Chat presence: `klea_utils/api/sessions.py` (`ChatPresenceRegistry`,
  `PUT`/`DELETE /chat/{user_id}/presence`), header constant in
  `klea_utils/ui/client.py`.
* HITL: `klea_utils/api/hitl.py`; ADR-0046 (interrupt/resume), ADR-0007
  (path permission).
* Event catalogue: `streams.md`; ADR-0040 (amends ADR-0013).
* App contracts: `rag_pkg/klea_rag/api/chat.py`,
  `agent_pkg/klea_agent/api/chat.py` (ADR-0031).
* Session context: `agent_pkg/klea_agent/klea_agent.py` `context_snapshot`;
  ADR-0032.
* Routers: `klea_utils/api/{health,sessions,messages,events,context,models,credentials}.py`.
