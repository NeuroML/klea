# Terminal UI: architecture and component contract

Status: in progress (ADR-0050).  This note is the companion to ADR-0050 and
governs the shared Textual client in `utils_pkg/klea_utils/ui/tui/` and the
per-app entries.  The TUI is an SSE consumer of the same `/query/stream`
endpoint the web client uses, so the event payloads are unchanged
(`system/streams.md`); this note covers only how the terminal frontend is
built and what it must preserve.  The shared `App`/`Screen` two-panel
skeleton, the thin per-app entries, the single run worker (basic
`progress`/`complete` streaming, turn-status states, and Stop/Retry), the
MIME-aware transcript, the inspector view, the status pane, session commands,
the HITL review/input, permission and state-edit panels, pending-interrupt
re-presentation, the `resolve_user_id` identity seam,
`--continue`/`--resume`, the session picker (rename/delete, via `Ctrl+S` and
`/sessions`), the per-role model dialog (`/model`), its provider
credentials dialog, the missing-model/API-key send gating, the app-slot status
extras, and the agent operating-mode, tool-access and project-root selectors
have landed;
the composition/slots are finalized with an I8 guard test, and the public
`docs/components/tui.rst` and `system/tui-testing.md` document the frontend.

## Overview

The TUI is a full-screen Textual application launched **in-process** by a new
`tui` subcommand (unlike the NiceGUI web client, which runs as a subprocess).
It connects to a running `klea-agent-serve` / `klea-rag-serve` over HTTP/SSE
and renders **one active session at a time**, with a summonable picker to
switch or resume.  It is a thin client (ADR-0026): the server owns sessions,
checkpoints and graph state; the TUI holds a hydrated projection (`ChatData`)
that it may discard and reload at any time.  The `headless` subcommand is a
third client of the same server: it posts one query to `/query/stream` and
prints the answer, with no UI and no local projection, attaching to a running
server or spawning a local one (`docs/cli/klea.rst`).

Data flow:

```mermaid
flowchart LR
    subgraph TUI["Textual app (klea_utils/ui/tui)"]
        SCREEN["Screen: two-panel split\n(chat | status)"]
        CTX["TuiContext: config, refs,\ncallbacks, slots, capabilities"]
        REDUCER["shared reducer\nui/stream_events.py"]
        STATE["shared state\nui/state.py"]
        CLIENT["shared client\nui/client.py + api/sse.py"]
    end
    SERVER["klea-serve / klea-rag-serve\n(FastAPI + SSE)"]
    APP["App entry\n(klea_agent / klea_rag)"]

    APP -- "compose + slots" --> TUI
    CTX --- SCREEN
    CLIENT -- "POST /query/stream" --> SERVER
    SERVER -- "progress/inspect/state/usage/tool/notice/\ncontext/interrupt/complete/error" --> CLIENT
    CLIENT --> REDUCER --> STATE --> SCREEN
```

## Layout

The screen is a horizontal split into exactly two full-height panels, like the
web page's chat column plus its right drawer.  The chat panel is the wider of
the two (a 3:1 split), so the status panel stays a narrow sidebar:

* **Chat panel** (left, full height): a view toggle between the transcript and
  the inspector, the turn-status line, the input, and the keybinding hints.
* **Status panel** (right, full height): the app title and server line, the
  operating-mode / tool-access selectors, the resolved models, the streamed
  state sections, and token usage (input, output, and cached reads when
  present).  The usage group is the `#status-usage` Collapsible: its title is
  the thread total in the compact abbreviated form (both that title and the
  plain-total fallback route through `_usage_line`), and its expanded body
  keeps the verbose format: it renders a provider > model > reasoning effort >
  usage tree.  A provider heading comes first, then the model name, then one
  row per reasoning effort beneath it, and finally that effort's input figure
  (with the cached subset when non-zero) and its output figure on two separate
  indented lines.  The tree is built by the shared `group_usage_by_model`
  helper in `klea_utils.ui.state`, so the terminal and web panes group the
  ledger identically.  The entries are seeded from `token_usage_by_model`,
  keyed by the effective model string; a key carrying no provider namespace
  falls back to a provider-less group, so no model entry is dropped.  The
  per-model rows come from the hydrated chat and from the live `usage` event's
  `by_model` mapping, both accumulated into `token_usage_by_model` as the
  events arrive, so a live turn fills them without a reload; when there is no
  breakdown the group shows only the plain total line.  A model string
  carrying a `#<variant>` suffix (for example `openai:gpt-4o#high`) keeps the
  full string as its ledger key, so the usage keys and the API
  `usage_by_model` projection are unchanged; the variant names the reasoning
  effort row, and a key with no variant lands in the `(default)` effort row.
  Each row's widget id is `usage-{provider}-{model}-{effort}`, and the
  `usage-in-...` / `usage-out-...` lines carry the same suffix, so two efforts
  of one model stay distinct.  Whether the group was left expanded persists as the
  `status_usage_expanded` key, alongside `status_models_expanded`.  The models
  group and the usage group follow one another as a single border-free block:
  no separator widget is mounted between them, neither group leaves a blank
  spacer row (`#status-models` and `#status-usage` both carry `margin-bottom:
  0; padding-bottom: 0`), and neither paints a drawn top border (`border-top:
  none` on both ids, clearing the `border-top: hkey $background` that Textual's
  `Collapsible` default would draw at the models/usage boundary; the scrolling
  state-section collapsibles keep their own keyline, except the first scrolling section whose top keyline is cleared so it never doubles the closing rule above it; a keyline is therefore drawn only between multiple state sections (N sections draw N-1 separators).  Everything
  up to (and including) the token usage is fixed, so it is always visible, and
  the single end-of-usage `status-divider` closes that static usage area: it is
  the last child of `#status-fixed`, sitting directly below the usage group,
  with no blank line between the last usage row and it, so it belongs to the
  fixed block and never scrolls with the state sections, which begin directly
  with the plan (the plan etc.).  A TUI session started before this change
  keeps the stylesheet it loaded at startup (`klea_utils` is installed
  editable), so restart the client to see the border-free block.
  State sections persist across turns rather than being cleared: starting a
  turn drops only the transient tool-round section, so the plan and other
  state stay visible until the streamed `state` events replace them.  That
  tool-round section's body shows only the grouped per-tool lines
  (`running` before dispatch, then `ok`/`error`) built from its `display`, and
  never the raw call payload: the round's `running_calls` records ride its
  `details` for the Stop path and are filtered out of the rendered body by
  `drop_not_displayed`, like the other not-displayed keys.  Each
  section's body is height-budgeted from its own content and scrolls inside
  itself once it overflows, so one long section never swallows the pane.  The
  plan section's heading carries the completion metrics, then the
  whitespace-collapsed goal block wrapped to the pane width.  It
  sits above that section's own height-budgeted scrolling body, so it stays
  visible while the
  plan's step list scrolls beneath it.  The heading preserves its newline and
  wraps the goal across as many lines as it needs; every other section heading
  stays a single ellipsised line.  The heading is pinned to the pane width with
  `width: 1fr`, so the wrap rules break the goal across those goal lines;
  this was measured at 120 and 80 columns.  The rule also sets
  `text-overflow: fold`, so a goal containing one long unbreakable token (a
  path, a DOI or a URL) still folds onto the following lines.  `wrap_plan_goal`
  (`utils_pkg/klea_utils/ui/status_layout.py`) collapses the goal's whitespace
  and wraps it to lines of at most
  `PLAN_GOAL_WRAP_CHARS` characters, charging the `Goal:` prefix against the
  first line's width.  It applies no line cap, so the whole goal is emitted and
  a complete goal carries no `...` tail; only a single token wider than the
  width is cut, and that cut carries the literal ASCII `...` on its line.
  Neither frontend
  supplies a measured pane width, so the CSS wrap is the backstop: a narrower
  pane re-wraps the pre-wrapped lines.  The plan section's
  `CollapsibleTitle` pins no height cap in the status panel's CSS, so the
  whole wrapped goal is painted instead of clipped, while `#status-scroll` and
  the web drawer keep the only pane scroll.  A `plan` heading stored or hydrated before the
  goal was put on its own line is not repaired: the heading comes solely from
  the live emitter, which formats the metrics and then `Goal:` on its own
  line, and the agent is unreleased, so no compatibility shim exists for
  pre-change stored data.  Textual CSS has no
  `white-space` property, so it must not be reintroduced (attempting it raises
  `StylesheetParseError`).  The collapsible gap is app-wide:
  `utils_pkg/klea_utils/ui/tui/app.py` `_CSS` sets `Collapsible > Contents {
  padding-top: 1; }`, so every collapsible keeps one blank row between its
  title and its body.  One row is the smallest expressible gap because
  Textual padding is measured in whole cells.  `status_panel.py` and the model
  dialog restate that top edge where they override `Contents` padding.
  The status panel's tool sections mount one plain widget per bullet line with
  the Markdown markers sanitized, so a Markdown first-block blank line cannot
  add a second row: the body's first row is content and carries no `**`.  The
  regression test pins that first row.  `docs/components/tui.rst` needed no
  edit for this.

The panes update in place rather than re-rendering wholesale.  The status
panel reconciles its sections by key and stamps a content signature on each
mounted section, so a section is re-mounted only when its content changed and
an unchanged one keeps its mounted widgets, its body and the reader's scroll
place (a streamed `state` event therefore repaints the one section it
updates, not the whole pane); the inspector
appends each new entry to the tail (a chat switch or an untrustworthy mounted
state falls back to a full rebuild), so already-mounted entries keep their
collapsed/expanded state.  Neither pane scrolls on its own: an update follows
the tail only when the reader was already at the bottom (within one line of
`max_scroll_y`), and otherwise the previous offset is restored, so a section
dropped above the viewport or a newly appended entry never yanks a
scrolled-up view.  Each inspection entry's body is height-bounded and scrolls
internally, so an expanded entry never swallows the pane; the pane keeps its
own scroll and the tail-follow rule above applies to the pane only.

Status-section bodies follow the same rule through `KleaScroll`
(`ui/tui/components/scroll.py`): a `VerticalScroll` subclass whose
`set_content()` captures the offset, swaps the body widgets, then either
follows the tail or restores the offset, so a reconciled section keeps the
reader's place exactly like the pane.  A section body's height is a
per-section budget computed from that section's own content by the
frontend-neutral `klea_utils/ui/status_layout.py`: its rendered line count
plus one is clamped to `clamp(5, lines + 1, 30)` and quantised up to a band of
5 lines, so a section that grows by a line or two while streaming does not
resize on every tick.  The budget bounds one expanded section only: only an
expanded body that actually overflows takes focus and scrolls inside itself,
so the arrow keys keep reaching the outer `#status-scroll`, which stays
authoritative for the pane's own scroll and the tail-follow rule above.

Because the status panel spans the full height, there is no separate
full-width header or footer bar; the title sits at the top of the status panel
and the key hints at the foot of the chat panel.  The two panels are
distinguished by slightly different background colours rather than border
lines.

```
+---------------------------------------------+----------------------+
| chat panel                                  | status panel         |
|                                             |  title: <app> | <srv>|
| ------------------------------------------- |                      |
|  [ transcript | inspect ]  <- view toggle   |  mode / access       |
|  ...messages...                             |  models              |
|                                             |  state sections      |
| ------------------------------------------- |  token usage         |
|  turn status: spinner | error+Retry | ...   |                      |
|  input (> ...)                   [Send/Stop]|                      |
|  keys: Ctrl+C copy | Ctrl+Shift+C stop      |                      |
+---------------------------------------------+----------------------+
```

## Component contract

Shared widgets live in `klea_utils/ui/tui/` with no app imports (invariant
I8); each app composes its own screen from them, mirroring the NiceGUI
`components/` split (ADR-0031).

| Component | Planned module | Responsibility | Web counterpart |
|-----------|----------------|----------------|-----------------|
| App + Screen | `ui/tui/app.py` | Textual `App`, keybindings, the single run worker | `components/bootstrap.py` + `page.py` |
| TuiContext | `ui/tui/context.py` | Config, element refs, cross-component callbacks, app slots, capabilities | `components/context.py` (`PageContext`) |
| Transcript | `ui/tui/components/transcript.py` | Message widgets, MIME-aware rendering | `chat_area.py` + `chat_bubble.py` |
| Input | `ui/tui/components/input.py` | Query entry, send/stop routing, `/` completion | `input_area.py` |
| Turn status | `ui/tui/components/turn_status.py` | Live heading, error+Retry, stopped, awaiting input | chat-area turn-status region |
| Status panel | `ui/tui/components/status_panel.py` | Full-height right panel: mode/access/project-root, models, state sections, token usage | `status_pane.py` |
| Inspector view | `ui/tui/components/inspector.py` | Inspect entries; a toggle view inside the chat panel | `inspector.py` |
| Session picker | `ui/tui/components/sessions.py` | `ModalScreen` list / switch / rename / delete | `chat_list.py` |
| Model dialog | `ui/tui/components/model_dialog.py` | `ModalScreen` per-role model editor (shared core in `ui/model_config.py`) | `model_dialog.py` |
| Credentials dialog | `ui/tui/components/credentials_dialog.py` | `ModalScreen` masked provider API-key editor (shared scopes) | `model_dialog.py` (credentials) |
| HITL | `ui/tui/components/hitl.py` + `state_edit.py` | Review / input / permission / state-edit panels | `choice.py` + status-region form |
| Commands | `ui/tui/components/commands.py` | Merged catalogue, dispatch, `/` autocomplete | `components/commands.py` |
| Shared state | `ui/state.py` | `ChatData` store + helpers | `web/nicegui/state.py` (moved) |
| Reducer | `ui/stream_events.py` | `apply_stream_event` | `web/nicegui/components/stream.py` (extracted) |
| Client | `ui/client.py` | Sessions, models, credentials, commands (`GET`/`POST`) | `web/nicegui/client.py` (moved) |

The three shared modules are extracted in Phase 1 so the web and TUI share one
source of truth for the event contract; NiceGUI-only drivers (`run_stream`,
`stop_stream`) stay in the web package.

Commands are the one place the TUI forwards rather than handles: it merges the
server catalogue (`GET /commands`) into its `/` menu and sends a server command
to the graph, which runs it.  The path-check and HITL toggles arrive this way --
`/pathcheck` (`strict|declared|off`), `/pathcheck-stance` (`deny|allow`) and
`/hitl` (`on|off`) -- so the TUI only dispatches them, with no local state of
its own.  The client commands (`/help`, `/new`, `/model`, `/stores`, `/export`,
`/sessions`, `/exit`) run locally; `/stores` lists the resolved stores
configuration and toggles a store for the session without editing the JSON
file.

Typing `/` in the composer lists the matching commands, and a command's aliases
match as well.  `Tab` completes a bare `/prefix` to the first matching
command's name plus a trailing space, so the next keystroke starts its
arguments, and it leaves the caret at the end of the completed text.  This
behaviour is shared with the web composer: both frontends complete a bare
`/prefix` the same way.  Completion covers command names and aliases only:
verbs and argument values are out of scope, and an input that is not a
matching `/prefix` (plain text, a value containing a space, a non-matching
prefix) leaves `Tab` to focus navigation.  A `Tab` pressed with a modifier
(Shift, Alt, Ctrl or Meta) is never consumed, so modifier+`Tab` keeps the
native focus navigation it has by default.

`Ctrl+T` switches the chat panel between the transcript and the inspector
panes.  The shortcut is bound to `ctrl+t` at the app level
(`KleaTuiApp.BINDINGS`).

`Tab` is deliberately not used for the toggle: it remains Textual's normal
focus-movement key, and the composer still consumes it for `/` command
completion (see above), so binding the pane switch to `tab` would steal both
behaviours.  `Ctrl+I` cannot be used either: a terminal encodes it as HT
(0x09), identical to `Tab`, so Textual cannot tell the two keys apart.

## Event consumption

The event catalogue and payload shapes are fixed by `system/streams.md`; the
TUI must not reinterpret them.  The transcript renders named message-dict keys
only and must never render not-displayed stream fields (`retry_count`,
`max_retries`, the tool round's `running_calls` records, which only the Stop
path reads from the stored `details`, and the nested `details` container key,
which is the `NodeStreamData` payload echoing itself rather than user data);
`drop_not_displayed` implements the filtering rule documented
in `devdocs/system/streams.md`.  Per
event:

| Event | TUI behaviour | Web counterpart |
|-------|---------------|-----------------|
| `progress` | Update the turn-status heading in place (no full re-render) | spinner label |
| `ping` | Ignored (keeps the SSE alive) | ignored |
| `inspect` | Append an entry to the inspector view (chat-panel toggle; `format_details` for `details`) | inspection pane |
| `state` | Update a status-panel section keyed by `data.key` or node label | status pane |
| `usage` | Accumulate token totals and the per-model breakdown in the status panel | token totals |
| `tool` | Append a message widget (MIME-aware, text fallback) | chat blocks |
| `notice` | Append a muted progress line (full content; collapsed until expanded) | collapsible transcript note |
| `token` | Not consumed (no live typing; see streams.md) | ignored |
| `context` | Store on the active chat; reconcile the status-panel mode/access/project-root slots | status pane + `context_hooks` |
| `interrupt` | Open the HITL / permission / state-edit panel; stop streaming until answered | chat ask form |
| `complete` | Append the agent message; set turn status idle | chat bubble |
| `error` | Turn status error; offer Retry when `resumable` | notification |

## Run model and invariants

One run is in flight at a time and is always attached to the active session
(ADR-0050, I1/I2).  A query starts the run worker; the worker drives
`stream_events`, feeds the shared reducer, and posts a message per event so
widgets refresh on the app loop.  Stop cancels the worker and best-effort
`POST /query/cancel`; a tool call still running gets a block saying it may
still be running (`apply_stopped_tool_round`, the same rows the server
stores).  A failure `resume` re-runs with `resume=True`; a HITL
answer/cancel re-runs with `interrupt_response` / `interrupt_cancel` (I6).
Retry availability is restored on load/resume from the hydrated chat's run
state (a pending interrupt, a resumable error status, or a persisted
unanswered user turn), not only from in-process error events.
Switching sessions is refused while a run is streaming.  A plain message
submitted from the composer during a run is likewise refused: the submit is
caught before the field is cleared, so the composed text stays in place and a
warning notification says a run is already in progress, while a real slash
command (for example `/exit` or `/sessions`) still dispatches mid-run.

A query is also blocked (with a warning pointing at `/model`) while a
**required** model or provider API key is unresolved
(`missing_required_roles` / `missing_credentials`); client commands still run,
so `/help` and the dialogs work before setup is complete.

The ADR-0050 invariants are the fitness function; this note adds the concrete
enforcement point for each:

| Invariant | Enforced by |
|-----------|-------------|
| I1 one run, attached | A single app-level run slot; the input worker is exclusive |
| I2 switch gated by run | The picker checks the run slot and refuses with a "Stop first" hint |
| I3 one reducer | The TUI imports `ui/stream_events.py`; no local event mapping |
| I4 thin client | Imports only `api/sse.py` + `ui/client.py`; rehydrate on load |
| I5 client-local identity | `resolve_user_id()` seam; local UUID sent only to loopback |
| I6 HITL is a pause | Answer/cancel goes through the same run, one action per request |
| I7 text fallback | The transcript renders `display` whenever a MIME is unrenderable |
| I8 app-agnostic shared code | No app import under `ui/tui/`; app controls via slots |

## Session model

* A keyed `{user_id}:{chat_id}` store with a single **active pointer**; the
  active session's messages and context are hydrated on create/switch/load,
  the picker lists server metadata (`GET /chat/{user_id}`), including each
  chat's first user query as a truncated preview.  The preview follows the
  highlighted chat and is shown below the Rename/Delete/Cancel buttons, so it
  does not crowd the session rows.  A chat whose server-reported `active` field
  is true has a run in flight in another session: its picker row carries an
  `[active]` marker, and deleting it is refused.  A chat that is merely open in
  another frontend session (no live run) carries an `[in use]` marker instead;
  when both apply, `[active]` takes precedence over `[in use]`.  The picker
  keeps the chat and notifies why the delete was refused from the server's
  `409` detail (`delete_chat_on_server` returns a `DeleteChatResult` carrying
  `reason`): `active_run` maps to "This chat has an active run. Stop it before
  deleting." and `open_elsewhere` to "This chat is open in another session.
  Close it there before deleting."  Any other failure keeps the chat and warns
  that deletion failed instead of misreporting an active run.  The server
  returns `409` from `DELETE /chat/{user_id}/{chat_id}` in both refusal cases.

  Open-chat presence is tracked per TUI process: the app mints one client id
  (`uuid.uuid4().hex`) at startup and sends it as the `X-Klea-Client-Id`
  header.  Every `load_chat` (startup, session switch, delete fallback and
  `/new`) registers the open chat with `PUT /chat/{user_id}/presence`
  (`{"chat_id": ...}`), a 10 s heartbeat refreshes that registration while the
  chat stays open, and exiting the app sends a best-effort
  `DELETE /chat/{user_id}/presence`.  The server keeps a presence entry for
  30 s after its last update (monotonic TTL, pruned lazily), so a crashed or
  killed TUI's chat unblocks without a clean release.  The chat-list response
  carries `open_elsewhere` alongside `active`, computed with the requesting
  client id (excluding the client's own open chat); the picker still lists
  every chat and refuses deletion while another client holds it open.
  The list itself has a bounded viewport and
  scrolls when a user has more sessions than fit, so every row stays reachable
  without the dialog growing past the screen.
* Create mints a chat id (coolname slug) and `POST`s it with no title, so the
  stored title starts empty instead of being filled from the id:
  `create_chat_on_server` posts only the `chat_id`, `api.create_chat` no longer
  substitutes a coolname slug, and `SessionStore.create_chat` stores the raw
  (empty) title.  The display name is always the stored title, and a stored
  title wins whenever it is set: `hydrate_chats` reads it from
  `GET /chat/{user_id}` (via `SessionStore.list_chats` / `_display_title`), and
  `ui.state.ensure_chat` seeds a new chat with an empty name.  A Title-Cased
  slug is a read-time fallback only (server `_display_title`, web
  `_render_chat_list`), used just to label a chat whose stored title is still
  empty.  A rename is reported, not silently dropped: `rename_chat_on_server`
  checks the PATCH status and returns a bool, updating the cached name only on
  success; a 404 (unknown chat) or any other non-2xx response is surfaced to
  the user -- a negative notification in the web UI, a `notify` in the TUI --
  instead of being ignored.  `SessionStore.rename_chat` reports whether a row
  was updated, and `update_chat` turns zero rows into a 404, so a rename
  against a chat that has vanished fails loudly.  The web UI dispatches the
  PATCH in one background task (its `/rename` hook is synchronous), and the TUI
  refreshes the chat header and picker only on success.  `--continue` resumes
  the most recently used session -- the chat with the newest `updated_at`,
  which message persistence, a rename or a model-override change all advance
  -- and `--resume <chat_id>` loads one.
* `klea list-sessions` is a fourth backend client: it prints the server's
  chats -- newest first -- one block per session, and takes `--limit`/`-n`,
  `--json` and `--no-preview`.  A block's header is
  `* <chat_id> | <last used> | <title>` (the title field and its `|` are
  dropped when the chat has no title), followed by the stored first-query
  preview (already truncated to `CHAT_PREVIEW_MAX_CHARS`, so it is never
  re-truncated) quoted verbatim on `> ` lines and closed by a lone `>`; a
  chat with no preview yet, or a `--no-preview` run, prints the header line
  only.  Consecutive blocks are separated by a single blank line, with none
  before the first or after the last.  `--json` still prints one array of
  `chat_id` / `title` / `updated_at` / `preview` objects.  The printed chat
  id is what `--resume` takes, and the newest entry is the `--continue`
  target.
* `user_id` resolves through one seam (`klea_utils/ui/identity.py`):
  `--user-id` > `KLEA_USER_ID` > a persisted host-local UUID, the last only for
  a loopback server (I5).  The identity key is the server app
  (`klea-agent` / `klea-rag`), shared with the web UI, so a local session
  opened in either frontend appears in both (ADR-0052).
* Model resolution keeps the three layers (ADR-0042).  The `/model`
  dialog seeds its fields from the active chat's effective models and
  Save writes **all shown roles** as per-chat overrides; only a genuine change
  is promoted into the session default ("last used"), so a new chat inherits
  the latest selection while an existing chat that has saved its own models
  keeps them.  The dialog and its post-save refresh are pinned to the chat
  they were opened for, so switching sessions while a fetch is in flight
   cannot copy one chat's models into another (issue 223).

## Model dialog capabilities

The `/model` dialog reads the selected provider's models.dev
capabilities through `fetch_catalogue_capabilities` (`api/sse.py`) and uses
them only to shape what it shows; it never gates on a capability it does not
know.

* **Capability note.** `capability_note` renders a short note in the role's
  panel when the chosen model does not accept a custom temperature
  (`temperature is False`). Any other value -- including a missing key, an
  uncatalogued model or an unreachable provider -- yields no note, so the
  widget stays hidden and the panel is unchanged for a model the catalogue
  does not describe.
* **Reasoning-effort selector.** `reasoning_effort_options` returns the values
  of the model's `effort` reasoning option (`low`/`medium`/`high`, ...). The
  per-role `Select` is shown only when that list is non-empty and offers
  `(default)` plus those values; the chosen effort is written into the model
  string as a trailing `#<effort>` (for example `openai:gpt-4o#high`), so it
  survives a save and reload. Picking `(default)` emits the plain string
  again, and an effort the model does not advertise falls back to the role's
  saved variant and then to `(default)`, so a stale value is never sent.
  The saved effort is restored into the select when the dialog is reopened,
  including for an uncatalogued model or a variant the model no longer
  advertises, and it is stored in the per-role override model string for both
  chat and session scope, so `models/active` returns it when a chat is resumed.
* **Unknown-capability fallback.** An uncatalogued provider or model, a `{}`
  answer or a failed fetch leaves both widgets hidden and nothing raises, so
  the dialog behaves exactly as it did before this feature.

The capabilities are fetched once per provider on load and again when a
role's provider changes, alongside the existing catalogue-model load; a
locked role's selector is disabled like its other fields.

## Commands (ADR-0047)


The TUI reuses `klea_utils/commands/common.py`: it validates `/`-input against
the merge of its client commands and the server catalogue (`GET /commands`),
runs client commands locally (`/help`, `/new`, `/sessions`, `/model`,
`/export`, `/exit`; later `/rename`), and forwards server commands (`/mode`,
`/access`) as the query.  The `/`-autocomplete is a Textual completion/
suggestion list over the merged catalogue.  TUI capabilities start empty (no
browser file picker); local-filesystem/shell capabilities are deferred with
the session-workspace work and are not needed for parity.

`/exit` (the command form of `Ctrl+Q`) stops any active run -- cancelling the
worker and sending the best-effort `POST /query/cancel` -- and then quits, so
it is safe mid-stream.  `/new` switches to a fresh, empty chat; like session
switching, it is refused while a run is streaming.

`/export` renders the active chat's transcript with the shared
`klea_utils/ui/export.py` helpers -- the same Markdown document and `<slug>.md`
filename the web UI offers as a download -- and writes it into the terminal
client's current working directory, reporting the written path.  It fails
cleanly when there is no active chat, the transcript is empty, or the file
cannot be written.

## HITL and permissions

HITL asks render inline as panels in the chat panel (`HitlPanel` for review /
input, `PermissionPanel` for path permissions, ADR-0007), not as modal screens:
the ask is mounted below the transcript and replaces the composer (the input
row is hidden while it is active), so the transcript stays scrollable.  A
review ask offers **Continue** / **Revise with feedback** / **Cancel** (wire
values stay `approve` / `revise`), an input ask one field per question, and a
permission ask allow-once / allow-session / deny per requested path; the
key-hints line shows the ask's actions.  The review ask's feedback field is a
`QueryTextArea` with `submit_on_enter=False`: it starts one line high, wraps
and grows to a capped height, and submits only through
**Revise with feedback** (Enter no longer submits; Ctrl+J inserts a newline).
That button starts disabled -- dimmed and not focusable -- and is enabled only
once the field holds non-blank text, toggled from the `TextArea.Changed`
handler.  The always-present hint row between the field and the action buttons
was removed, so the `Feedback (required to revise)` placeholder is the only
cue.
Typing in the field never opens the command suggestions, which only the
composer drives.  Both the review field and every input ask field keep a
permanent `$primary` border and a `$primary 15%` fill, so they read as editable
while unfocused; focus then brightens that same border to full `$primary`.  The ask bodies are spaced for readability: each section
title is set apart, the body carries a quiet left gutter plus top/bottom
margins, and the question line is muted.  A permission ask
shows the full target path (middle-truncated only for pathological values),
the session approval directory when it differs, and the tool-call context.
The context is a bounded window centred on the detected token, which is
reverse-highlighted, followed by an omitted-character/line note.  Because
discovery normalises a token before it is recorded, the window may instead
centre on a recovered fragment of it -- the stripped token, then its basename
when the longer forms do not occur in the value (see
``path_detect._recover_anchor``) -- so a normalised token is not hidden inside
a plain middle truncation, which remains the last resort only.  The snippet
and its offsets come from the server payload, so the terminal and web asks
render the same window.
Input asks show each question under its blocked step heading and carry no
plan-history sections; a multi-question ask separates its question and input
sets with the `Rule` widget carrying the `hitl-question-divider` class (N
questions give N-1 dividers, none above the first or below the last), matching
the permission panel's existing `Rule()` convention.

A review ask does not carry its plan in the panel: the plan is appended to the
transcript as ordinary entries (ADR-0046).  The headline/question entry comes
first, then one entry per non-empty section, each rendered by `MessageBlock`
with the `plan` role and its `$primary` tint, so a long section is clipped and
expanded by the block itself rather than by the ask.  The panel is therefore a
footer-only action bar (`hitl-review-bar`, `height: auto`) holding **Continue**
/ **Revise with feedback** / **Cancel** and the feedback field, so the plan
stays in the scrollable transcript while the answer controls stay pinned
beneath it.  A third `chat | inspect | review` pane was considered and
rejected: the plan belongs in the transcript the reader already scrolls, and
the two-pane toggle specified by ADR-0040 is unchanged, so no extra view
exists to switch to.  Decisions are shown in
the transcript via
`klea_utils/api/hitl.py:render_interrupt_response` so live and reloaded text
cannot drift.  A pending interrupt is re-presented on load/switch from
`GET /chat/{user_id}/{chat_id}/context` (`pending_interrupt`), matching the web
(ADR-0046).

Plan review content persists as ordinary transcript rows, so a reloaded chat
shows the same entries a live pause does.  The stored question row carries the
ask's headline and question, and each section becomes one `notice` row whose
metadata names `kind=plan_review`, its `header` and the ask's `interrupt_id`;
`klea_utils/ui/client.py:server_message_to_data` maps such a row back to a
`plan` message and keeps its `interrupt_id`, so a reader never sees a section
twice.  The live path appends the same rows through `append_plan_entries`,
which skips the append when a message already carries that `interrupt_id`, so
the id is the idempotency key for the live and hydrated forms alike: a pending
interrupt re-presented on load or switch reuses the stored rows instead of
adding second copies.  The web chat needs no plan branch for this: its
`chat_bubble.py` falls back to the agent rendering for a role it does not
branch on, so a persisted `plan` row reads as an agent bubble there.

The answered decision is mirrored into the transcript once, through the same
decide path: the resume handler appends the user turn from
`interrupt_display` before restarting the run.  A second `Decided` (for example
Escape after a button press) finds no live panel and a consumed interrupt id,
so it appends nothing and resumes nothing instead of answering twice.

## HITL dialogs

The input and permission asks share one visual grammar, so a long ask stays
readable while the transcript keeps scrolling beneath it and the panel does not
change height under the reader (ADR-0046, ADR-0007).  The review ask shares
their footer and button styling only: its content is transcript entries (see
above), so its panel is the compact footer bar and nothing more.

Inside a panel only the prompt text scrolls.  The input and permission asks
put their payload in a
`VerticalScroll(classes="hitl-text")`, and the shared base rule
`HitlDecisionPanel .hitl-text` gives it `height: 1fr; max-height: 100%` with
`overflow-y: auto`.  It therefore takes exactly the rows the auto-height
`Vertical(classes="hitl-footer")` beneath it leaves, and is the only region
that scrolls; the panel itself does not scroll, so the reader's place is kept
while the payload scrolls internally.  The footer -- the Submit/Cancel or
Save/Cancel row -- stays pinned to the panel bottom, so a long ask never
pushes its action buttons out of view.  An input ask puts each answer field
inside the scrolling payload directly under its own question, so the fields
scroll with their questions while only the Answer/Cancel buttons stay in the
footer.  The review ask is the exception to that body/footer split: its plan
lives in the transcript, so the panel carries no `.hitl-text` body at all and
its feedback box and buttons sit in the footer, whose `height: auto` keeps the
bar compact.  `PermissionPanel` previously
overrode the text rule in its `DEFAULT_CSS` to the same `1fr` / `100%`; that
override was removed because the base rule now covers it.  `StateEditPanel`
is the exception: only its Save/Cancel row is pinned, while its per-field
editors scroll inside the payload region above it.

The permission ask groups its paths by plan step when several paths are
requested: with more than one requested path the step heading moves into each
path's own pane, while a single requested path keeps the unchanged flat layout.
`_step_static(line,
coverage)` renders one bold `Step N: summary` heading on the same markup-free
Rich `Text` as the muted notes below it, and `_wrap_heading` collapses the
summary onto at most `STEP_HEADING_MAX_LINES` (2) lines of
`STEP_HEADING_WRAP_CHARS` (76), cutting a long tail with an ASCII `...`, so a
pathological plan summary cannot flood the panel.  `_group_coverage` counts the
group's requests by `kind` into one `N paths: X outside the project, Y
sensitive` line (the noun is singular for a single path, a zero-count category
is dropped, and an unknown `kind` is counted in a trailing `unknown` bucket),
while `_group_also` unions the further steps of every multi-step request into
one sorted, de-duplicated `Also serves step N` line beneath the heading instead
of one hint per row.  Both notes ride the heading's renderable and are styled
`dim`, so they read as notes and are never bold.  A sticky heading was
deliberately not implemented: it would need per-scroll reflow inside a panel
that must keep a fixed height, so the heading stays inline with its group.
`devdocs/system/web-theming.md` needs no change for the parallel web layout:
the form introduced no new class or token, drawing the group divider with
`ui.separator()` and reusing the existing `text-grey-6` (dark-mode
`--klea-muted`) mapping for its muted labels.

* **Section containers.** Every logical part of an ask -- the
  summary, the questions, the requested paths -- is one section container with
  its own heading and a blank line before the next, not a run of loose labels.
  A section owns its rows, so the panel can be rebuilt section by section
  without reflowing the rest, and a `Rule` separates the fixed chrome (heading,
  actions) from the scrolled body.
* **Section titles come from the payload.** Each section's `title` is shown
  verbatim, falling back to `Details` when it is empty, and rendered once: a
  multi-section ask uses it as that section's collapsible header, while a
  single section shows it as a plain heading above its body.  No synthetic
  `Option N` label is added, so the heading is the backend's title and nothing
  else.
* **Review content is transcript presentation.** A review ask's headline and
  its non-empty sections are appended to the transcript as `plan`-role entries,
  never as panel widgets, so expanding one is ordinary transcript browsing and
  can never choose a section, resubmit it or change what the ask will submit.
  The answer still comes from the footer bar's action, so a stray
  expand/collapse cannot alter the run.
* **Empty-feedback guard.** An action that requires feedback (request changes,
  or a question marked as needing text) never submits an empty value: it moves
  focus to the field and shows the short hint there instead of closing the
  panel or posting a blank answer, so the reader keeps their place and the
  guard reads the same in every ask.
* **Permission blocks.** A permission ask groups its requests one block per
  requested path: each block carries a numbered title (`1. <path>`, `2. ...`),
  the tool-call context beneath it, and the muted hint/coverage text -- the
  session approval directory when it differs, the allow-once / allow-session /
  deny note -- in the `notice` role, so coverage reads as guidance rather than
  as part of the path.  A `Rule` closes each block and separates it from the
  next, so a multi-path ask is scanned one request at a time and the numbering
  never drifts from the decision rows.
* **Detected-path context.** The tool-call hint is rendered by
  `PermissionPanel._hint_renderable` as a styled `rich.text.Text`, not a plain
  string, so the reader can see *why* a guess is being gated and *where* it
  came from.  It lists the tool and argument, then the detected path with its
  `confidence_reason` (for example `heuristic: found in the argument value`,
  `declared by the tool`), then a `Context:` line holding the bounded
  `argument_preview` with the detected token reverse-styled in place using
  `preview_token_start`/`preview_token_end`, followed by a parenthetical note of
  the characters elided at each side (`preview_omitted_before +
  preview_omitted_after` as chars omitted before/after) and the token's
  `token_line` of the preview's total lines.  A request with no token offsets
  (an older checkpoint) falls back to `_hint_text`, the same hint with its key
  labels bold and no token highlight, so the panel always renders; the two
  forms read the same, only the highlight differs.  Every path-check key label
  is bold for both detected and declared path checks, independent of preview
  offsets: `Session approval covers:`, `Tool:`, `Argument:`, `Detected path:`,
  `Context:`, `Covers:` and `Source:`, plus the tool and argument names in the
  `_hint_text` fallback.  The API transcript also renders the permission
  decision label (`Allowed once`, `Allowed for session`, `Denied`,
  `Not a path`) bold on its own line, so a reader never mistakes a label for
  part of the value.

  ```
  1. Outside project path: /tmp/outside.txt
     Session approval covers: /tmp
     Tool: run_command
     Argument: command
     Detected path: /tmp/outside.txt (heuristic: found in the argument value)
     Context: ... cat /tmp/outside.txt; ... (12 chars omitted before/after,
     line 1 of 1)
     Covers:
     - /tmp/outside.txt
     ( ) Once  ( ) Session  ( ) Not a path  (o) Deny
  ```

  Above the values, every key label (`Session approval covers:`, `Tool:`,
  `Argument:`, `Detected path:`, `Context:`, `Covers:`) is shown in a bold
  style (a code block cannot carry it, so the sample spells them as plain
  labels), for both detected and declared path checks; the `Context:` token is
  shown in reverse video (the `<path>` span above), and with no offsets the
  same lines still render with bold key labels and the token is not
  highlighted.

## App composition

`klea_agent/ui/tui/` composes the shared screen and registers the operating
mode and tool-access selector slots (ADR-0030/0037); `klea_rag/ui/tui/`
registers none.  Both entries are thin (`run_agent_tui` / `run_rag_tui`,
mirroring `run_agent_web`) and pass only the title/prefix/app-name and page
builder.  The registered controls are `Callable[[TuiContext], Widget | list]`
renderers in `TuiContext.status_extras`; `StatusPanel` mounts them above the
streamed state, so a state refresh never disturbs them, and rebuilds them on a
`context` change (so a control follows the checkpointed state).  The agent's
`status_ui.mode_access_status_extra` (a compact one-line ``mode | access``
display, with full access in the theme's error colour) and
`project_root_ui.project_root_status_extra` (the project root) are read-only
displays with no buttons; `mode_ui` / `access_ui` hold the mode/access
vocabulary and the helper that resolves the chat's effective value.  A control
that must run a query posts a shared `SubmitQuery` message
(`ui/tui/events.py`), which the app routes through
`submit` (commands and the setup gating still apply).

## Client context

The TUI forwards a per-run client context with every query (and retry/HITL
resume): its working directory, its full environment, and its Python
interpreter.  Defaults are `os.getcwd()`, `os.environ`, and `sys.executable`;
`--cwd`, repeatable `--env KEY=VALUE`, and `--interpreter` override them, and
`--no-client-context` disables forwarding.  The server accepts it from a
loopback peer only; a non-loopback server is skipped with a note.  The context
is runtime data: it is never persisted, and a changed context recreates that
session's bundled MCP client.  See `session-mcp-context.md` and ADR-0055.

## Rendering and non-goals

* Markdown renders through Rich; diffs (`text/x-diff`, `text/x-patch`) and
  code (`text/x-<lang>`) render with syntax highlighting.  MIME selection
  mirrors the web's `chat_bubble` rules.  As in the web UI, a **user** message
  is shown verbatim (no Markdown decoration) so literal underscores, `#`,
  line breaks and pasted code are preserved; only agent/system messages render
  as Markdown.
* **Selection/copy**: free-standing text widgets use `SelectableStatic`
  (`components/selectable.py`).  It keeps the Rich Markdown/Syntax/Group
  renderables instead of switching to Textual's native `Markdown` widget: one
  MIME-aware render path, a pure `render_message`, and no fenced-code or
  tool-header rewrite.  The subclass adds the two pieces the generic Rich path
  lacks (`render_line` cell offsets and `get_selection` extraction); see its
  class docstring for the full decision record.  In the transcript a plain
  click still expands/collapses a long message; a drag selects text and
  suppresses the toggle (`MessageBlock.on_click` checks the screen selection).
  Ctrl+C copies the selection; Ctrl+Shift+C stops a run, with F12 as the
  fallback (Ctrl+X is TextArea's cut).  Rich selections are tinted by
  `SelectableStatic` itself (Textual ignores selection styling for
  `RichVisual`), and blank lines are padded so a drag can end there.  Copying
  uses OSC 52 plus a best-effort system clipboard tool (`wl-copy`, `xclip`,
  `xsel`, `pbcopy`, `clip`) and shows a brief confirmation notification.  In a
  remote/SSH session only OSC 52 or the terminal's own selection reaches the
  local clipboard.
* **Non-goals / known divergence**: no inline media (text fallback, ADR-0040);
  HTML tables/alerts degrade to plain renderables; no live token typing
  (`token` stays unconsumed, streams.md); no always-visible session sidebar.
* **Per-block timestamp**: each `MessageBlock` closes with one footer row
  (`.message-footer`, a `Horizontal` of `height: 1`) holding the overflow hint
  on the left and the timestamp on the right, both sourced from
  `state.MessageData` (`stamp`).  The `.message-more` hint is content-sized and
  only shown when the body overflows; the `.message-stamp` takes the rest of
  the row (`width: 1fr`, `text-align: right`) and is always rendered, so the
  timestamp stays right-aligned whether or not the hint is present.  The two
  remain separate widgets, so the hint's display gate, the click-to-toggle and
  text selection behave as before, and the stamp stays out of the selectable
  body.

## Transcript windowing

The transcript keeps every message dict in `Transcript._messages`, so a
rebuild, an export or a session reload still sees the whole conversation, but
it mounts only a bounded window of message blocks, so a long session does not
grow the widget tree without limit:

* `WINDOW_SIZE` (40) is the hydration window mounted by `set_messages`: a
  freshly loaded transcript builds at most this many message blocks around the
  tail of the conversation.
* A live session mounts each message as it arrives and evicts the oldest block
  only once the mounted count reaches `MAX_MOUNTED` (80), so the widget tree
  stays bounded while the newest messages remain visible.
* Scrolling to the top mounts `SCROLL_BATCH` (20) older blocks per step, so a
  long transcript is paged in on demand.  The reader's viewport position is
  preserved across each step, and trimming to `MAX_MOUNTED` drops the newest
  end first, so paging older blocks in never unmounts the ones the reader has
  scrolled back to.
* Scrolling back down to the bottom re-mounts the newer blocks that trim
  evicted, up to `SCROLL_BATCH` (20) per step, so a reader who paged home and
  then returns to the tail gets the newest messages back.  The oldest end is
  then trimmed to hold `MAX_MOUNTED`, so the same cap bounds the window in
  both directions.  The mounted range is tracked as one oldest mounted index
  plus the mounted count, so the window stays contiguous and a block's
  position is derived from that start rather than probed per block.
* A transcript reset (`set_messages`) serialises resets through `Transcript._reset_lock`, so a rapid second `/new` waits for the first reset to finish and then removes and replaces its window; resets cannot interleave. Before its first await the reset publishes the new `_messages` and `_mounted_start` and holds both loading guards on, then bumps a loader generation after removing the old blocks and releases the guards only once the fresh window is mounted. An in-flight `_load_older` or `_load_newer` worker whose generation is stale aborts instead of mounting around a detached anchor (so a reset during scrollback loading cannot raise `MountError`), and `_evict_oldest` records the generation before detaching blocks and skips shifting `_mounted_start` if a reset ran meanwhile. A scroller clamp fired while the old blocks are removed cannot start a loader against the previous window, so `/new` leaves only the new chat's blocks mounted. The guards are released in a `finally`, so a reset that raises or is cancelled cannot leave scrollback paging permanently off. The generation captured before removal is retained as a defensive ownership check for guard release and mounting; the `_reset_lock` is what serialises overlapping resets. Known narrow residual: if a loader has already issued `await self.mount(...)` when a reset removes the old children, that one mount can resolve after the removal snapshot and leave a stale block; all later mounts are generation-checked.

An unmounted block loses only its transient view state: an expanded long
message falls back to its collapsed form, and any text selection or focus
inside it is dropped.  The content itself is never lost, because the message
stays in `_messages` and is rendered again when the block is re-mounted.

## Status-panel repaint

`_reconcile_sections` stamps each mounted state-section widget with a signature
of the content it was built from and leaves a section whose signature is
unchanged mounted in place, so a streamed `state` event repaints only the
sections that actually changed.  The skip keeps the per-event cost bounded and
preserves the reader's scroll position; a rebuilt or removed section keeps no
stamp, so it is rendered from scratch.

The web chat area (`chat_area.py`) follows the same rule: it scrolls the
transcript to the newest message only when that chat's message count grew,
tracked per chat on `PageContext`, so expanding an older message or any other
re-render of an unchanged message set leaves the viewport where it is.

The web transcript pages this window the same way: reaching the top mounts
`SCROLL_BATCH` (20) older messages per step and trims the newest end, and
reaching the bottom re-mounts the newer messages while the oldest end is
dropped, so the mounted window stays bounded by `MOUNTED_MESSAGE_LIMIT` while
the store keeps every message.  Expanding a bubble never moves the pane: the
toggle flips the block's collapsed class and its control label in place and
records the choice in the chat's `expanded` set, so the transcript is not
rebuilt and the viewport stays put.  The control is a labelled button (`Show
  more` / `Show less`) rather than an icon, and it is rendered only when the
  body overflows its collapsed height, so a block that fits carries no toggle.
  The collapsed wording is prefixed with the shared truncation glyph, so the
  control also reads as clipped and drops the marker once expanded.  Each
  block's footer is one row: the control first, then a right-aligned group
  holding the timestamp and the copy button, so the control's presence never
  shifts the stamp.

The web transcript also bounds its widget tree: `MOUNTED_MESSAGE_LIMIT` (80)
in `utils_pkg/klea_utils/ui/web/nicegui/components/chat_area.py`, applied in
`_render_messages`, mounts only the newest window of message bubbles and leaves
older ones unrendered.  Nothing is lost: the chat store keeps the full message
list, which `/export` and hydration read.  The bound covers live appends during
a turn as well as a session resume, and the scroll rule above compares the full
store count, so a trim neither suppresses a real append's scroll nor scrolls on
a same-set re-render.

## Spinner lifecycle

`_run_query` stops the turn spinner unconditionally in its `finally` clause
through `TurnStatus.stop_spinner()`, so the spinner never keeps running once a
run has ended.  This includes a stream that closes with no terminal event at
all (no `complete`, `error` or `interrupt`), where nothing else would clear
it.  `stop_spinner()` only tears down the timer: it leaves the `show_*` status
label in place, so the last heading (a stopped or error line, for example)
stays visible instead of being cleared.

## Glyphs

Every status marker the TUI draws comes from one table,
`ui/glyphs.py` (`GlyphSet`), so a frame never mixes Unicode and ASCII
characters and a single environment variable switches the whole interface:

| Field | Unicode | ASCII | Drawn as |
|-------|---------|-------|----------|
| `success` | `\u2714` | `[ok]` | a completed step / passing check; a clean tool block's header |
| `failure` | `\u2718` | `[x]` | a failed step; an errored tool block's header |
| `pending` | `\u22ef` | `...` | an in-flight or not-yet-run step; a muted notice line |
| `agent` | `\u25c6` | `*` | the bullet preceding an agent turn |
| `prompt` | `\u276f` | `>` | the input prompt caret |
| `separator` | `\u2502` | `|` | the vertical rule between panes / rows |
| `overflow` | `\u2026` | `~` | the truncation marker for clipped text |
| `marker_ok` | `[\u2714]` | `[x]` | a completed / passing status-section item |
| `marker_error` | `[\u2718]` | `[!]` | a failed status-section item |
| `marker_current` | `[\u203a]` | `[*]` | the item in progress, or the most recently reached |
| `marker_pending` | `[\u25cb]` | `[ ]` | a status-section item that has not started |
| `marker_plain` | `[\u00b7]` | `[-]` | a status-section item with no recognised role |

Every marker is bracketed in both tables, so a rendered marker reads as a
marker instead of running into the item's own text.  `role_marker` maps a
status role to its field and falls back to `marker_plain` for an unknown or
non-string role.  Consecutive step items in a status section are separated by
one blank line, with no separator before the first item or after the last.

Unicode is the default.  `get_glyphs(stream=sys.stdout)` picks the ASCII
table from the following checks, evaluated in this order:

1. `KLEA_TUI_ASCII` is truthy (`1`, `true`, `yes`, `on`; case-insensitive,
   surrounding whitespace ignored) -- the explicit override, so it wins over
   every heuristic below.
2. The stream is not a TTY (`isatty()` is false, or the stream has no
   `isatty`): redirected output, a pipe or a CI log capture, so ASCII.  This
   is checked before the encoding and `TERM` heuristics, because redirected
   output is the case most likely to mangle or mis-measure glyphs.
3. The stream's `encoding` is not UTF-8/UTF-16: a known non-UTF-8 locale, so
   ASCII.
4. `TERM` is `dumb` or `unknown`, so ASCII.
5. Otherwise Unicode.

The encoding step distinguishes a *known* encoding from an *unknown* one.  A
stream with no `encoding` attribute counts as unknown: it is treated as
Unicode-capable only when the stream is still attached to an interactive
terminal (step 2 already let it through), and as ASCII otherwise, since a
redirected stream that declares no encoding is the unreadable case.  Anything
ambiguous therefore degrades to ASCII, which keeps the TUI readable over a
pipe, in redirected output and CI log capture, on `TERM=dumb`, and under a
non-UTF-8 locale.  The transcript resolves the table once at component init
(`Transcript.__init__`) and passes that `GlyphSet` down to every message block,
so a whole session shares one table.

## Role tints

Colours are roles, not literals.  `ui/tui/theme.py` maps each role to a Textual
semantic color token, so a theme change re-colours the interface consistently:

| Role | Token | Meaning |
|------|-------|---------|
| `user` | `$text` | the human's own input echo: a passive, already-sent block |
| `path_approval` | `$text` | the inline prompt asking the human to approve a path |
| `agent` | `$surface` | agent turn text: the raised base layer of the screen |
| `tool_success` | `$success` | a tool call or check that completed cleanly |
| `tool_error` | `$error` | a tool call that failed or was rejected |
| `current` | `$text` | the item in progress, or the most recently reached, in a status section; rendered bold, so the emphasis does not come from colour alone |
| `notice` | `$warning` | non-fatal warnings and advisory banners |
| `composer` | `$surface` | the input composer / prompt area |

The `user` role no longer uses `$panel` or `$accent`.  `$panel` sits too close
to the screen background, so the human's own echo was easy to miss and hard to
read; `$accent`, in the default Textual themes, belongs to the same warm family
as `$warning`, so the user block read as a notice.  `$text` is the neutral,
high-contrast foreground that every Textual theme guarantees against
`$background`/`$surface`, so the echo stays legible on its `$primary`-tinted
bubble and reads as a passive, already-sent block.  It is also the token
furthest from the warm notice hue, so `user` and `notice` are told apart by
three independent cues rather than hue alone: a neutral bold foreground
(`$text`) versus a warm advisory one (`$warning`), the tinted `$primary 15%`
bubble versus the notice's plain background, and the role label/gutter in the
transcript.  `path_approval` shares `$text` so the inline approval prompt
stands out from the surrounding content without reading as an error; its
emphasis comes from its label and interactive chrome, not from a separate hue.
`notice` stays on `$warning`, which is where advisory text semantically belongs.

`get_role_tints()` returns a defensive copy so a widget can annotate or filter
its own view without mutating the process-wide defaults.  The transcript does
not hand these tokens to Rich: it resolves each `$token` through
`app.get_css_variables()` once per rebuild and passes the resulting colours to
`render_message`, which falls back to plain bold for a role the active theme
leaves uncoloured.

## Buttons

Every button in a dialog, the HITL asks and the command surfaces is built by
one factory, `action_button` in `ui/tui/components/buttons.py`, so the same
action looks and behaves the same in every panel.  The factory takes the label
text, the id the owning panel routes back to itself, and three optional knobs:

* `variant` -- the Textual semantic variant, chosen by meaning, never by
  colour (see below).
* `flat` -- defaults to `True`, so a button renders as flat, bordered chrome
  instead of a filled block.  These buttons sit inside the chat panel, the ask
  panels and the status panel rather than in a toolbar, and a filled block at
  that size competes with the transcript for attention; the flat form keeps the
action reachable without making it the loudest thing on screen.  `flat=False`
is the exception for a lone call-to-action that should dominate its row.
* `compact` -- shrinks the padding and the label so that three buttons fit on
  one row (the review ask's continue / revise-with-feedback / cancel).  Without
  it the third button wraps, which changes the panel height and shifts the
  transcript under the reader.

Variant is a statement about consequence, not about emphasis:

* `default` for the ordinary cases -- Cancel, dismiss, close and the neutral
  secondary action of a panel.  Cancel is never coloured: `default` says "this
  is safe and reversible", so it stays visually quiet and can be reached
  without reading the label first.
* `error` only for a destructive confirm -- the button that deletes a session,
  discards an edit or otherwise destroys state the server cannot restore.  It
  is reserved for exactly that: spending `error` on a validation failure or a
  plain "no" trains the eye to ignore the one colour that must mean danger.
* `primary` for the affirmative action that commits the panel's change
  (approve, save), the single button in a row allowed to draw the eye.

## Theme persistence

The selected theme is a sticky local preference: it survives restarts and is
shared by every TUI session started by the same user on the machine.  It is a
client-side setting only -- it is never sent to the server and carries no
session or identity data.

* **Location.** The preference lives in `tui_settings.json` inside the
  platform-specific user config directory resolved by `platformdirs`
  (`user_config_dir`), i.e. the ordinary per-OS location for user-level state
  (`~/.config/...` on Linux, `~/Library/Application Support/...` on macOS,
  `%APPDATA%\...` on Windows).  The file holds UI preferences only (today just
  the theme name), so a corrupt or hand-edited copy can never affect server
  state.
* **Load.** `load_theme_preference()` runs from the shared `App.__init__`, so
  the stored theme is applied before the first screen is composed and the TUI
  never flashes the default theme first.  It reads the settings file, checks
  the stored name against the themes the active Textual build provides, and
  sets `App.theme`; a missing file, unreadable JSON, or an unknown theme name
  leaves the default theme in place instead of raising, so a broken settings
  file cannot block start-up.
* **Save.** `watch_theme` is the reactive watcher on `App.theme`: every change
  -- from the theme selector or any other control -- rewrites the settings
  file with the new name once, so the choice is persisted immediately rather
  than at exit (a crash or `Ctrl+Q` therefore never loses it).  The write is
  best-effort and non-fatal; a failure is reported and the session continues
  with the theme it already applied.

The theme name is the only key the TUI persists; run state, sessions and
checkpoints stay on the server (I4).

## Testing

Textual's in-process `run_test()` pilot drives the real app against a canned
fake backend, mirroring the web UI tests (`system/web-ui-testing.md`); the
shared state and reducer have framework-agnostic unit tests.  The harness
(fake backend, fixtures, gotchas) is described in `system/tui-testing.md`.

## Pointers

* Decision: `adr/0050-textual-tui.md`.
* Events and payloads: `system/streams.md`, `system/api-sse-sequence.md`
  (ADR-0040, ADR-0013).
* Reused contracts: `api/sse.py` (SSE client), `commands/common.py`
  (ADR-0047), `api/hitl.py` (`render_interrupt_response`, ADR-0046),
  `ui/inspect_format.py` (`format_details`).
* Related: ADR-0026 (client-server), ADR-0031 (apps own UI composition),
  ADR-0043 (single active run per thread), ADR-0007 (path permissions),
  ADR-0030/0037 (mode / access).
* Code: `utils_pkg/klea_utils/ui/{state,stream_events,client}.py`,
  `utils_pkg/klea_utils/ui/tui/`, `agent_pkg/klea_agent/ui/tui/`,
  `rag_pkg/klea_rag/ui/tui/`.
* Public docs: `docs/components/tui.rst`; tests: `system/tui-testing.md`.
* Web counterparts: `ui/web/nicegui/{state.py,client.py,components/*}`.
