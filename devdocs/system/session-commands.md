# Session commands: catalogue and contract

Status: implemented (framework).  The framework is decided in ADR-0047
(`adr/0047-session-command-framework.md`); this note holds the command
catalogue and the per-command contract.  The framework, the web and TUI
routing / autocomplete, and the first commands (`/help`, `/mode`, `/access`)
are implemented;
further commands are added as they land, and a command whose decision is hard
to reverse may graduate to its own ADR.

## Model (from ADR-0047)

Commands are **user-invoked tool calls**.  The backend publishes its
**server-side** catalogue via `GET /commands`; each frontend owns its
**client-side** commands and merges the two for its menu and validation, so
the graph never needs to know a frontend's commands (a client-side command
reaching the graph is simply unknown).  Each frontend routes an input
starting with `/` by the command's class; the graph exposes a command node
that mirrors `ToolsPicker` / `ToolsCallerNode`.

**Invocation, not LLM usage, is the distinction.**  A command is *user*-invoked
(a `/`-prefixed input), never chosen by the model.  The *dispatch* is
deterministic: the graph routes a `/`-query straight to the command node,
skipping the guard/mode/planner LLM nodes.  But a command's handler **may**
itself use an LLM -- a workflow command such as `/compact` (summarise memory)
or `/init` (generate project guidance) does.  So "user-invoked" does not mean
"LLM-free": some commands are pure state changes (`/mode`, `/access`), others
call a model.

Catalogue entry fields:

```
name, aliases, summary, arg_hint,
subcommands?: [{name, summary, arg_hint}],
side: server | client,          # execution host, not "which frontend"
klass: ui | session-state | workflow | prompt,
while_streaming: block | allow,
persists: none | checkpoint | message,
capabilities?: {local_fs, local_shell, file_picker, ...}
```

* **side** = execution host: `server` (graph/tools backend) or `client`
  (the frontend process host).  A `server` command's effect follows the
  executing host; an external MCP server runs on its own host.
* **subcommands** = first-class verbs (e.g. `/sessions switch`).  When present,
  the first argument selects the verb (`resolve_subcommand`), the remaining
  arguments are the verb's own, and the command's single handler branches on
  `ParsedCommand.verb`.  A bare command (`verb == ""`) is the command's default
  behaviour (e.g. a listing).  An unknown verb is rejected with a usage
  message; verbs carry their own `arg_hint` and have no aliases.  The `/`-menu
  autocompletes verbs (and verb names are transported in `GET /commands`).
* **klass**: `ui` and client `session-state` run in the frontend;
  `server`/`workflow` run in the graph; `prompt` is a frontend-expanded
  template that becomes a normal query.
* **persists**: `none` (pure UI), `checkpoint` (state change, no chat row),
  `message` (enters the LLM's action history as a real turn).
* **capabilities**: standard vocabulary, so frontends filter consistently.
  Starting set: `local_fs` (read/write the frontend host FS), `local_shell`
  (run on the frontend host), `file_picker` (native picker / upload).

## Dispatch

* Frontend: `/`-prefixed input is parsed against the **merged** catalogue
  (the frontend's own client commands plus the server catalogue from
  `GET /commands`); `//` escapes a literal `/`.  `ui`/client commands run
  locally; an unknown command is an error plus `/help`; a server command is
  forwarded as the query.  A client command's output is rendered as a
  `system` block in the active chat, creating one if the command is the
  session's first input (a chat is the transcript host, so the output is not
  a transient notification).  A suggestion list over the merged catalogue
  (filtered by `capabilities`) autocompletes as the user types `/prefix` and
   inserts a command when an item is clicked.  The list itself has no keyboard
   navigation (Up/Down, Escape): typing the command and pressing Enter is
   sufficient, and an unconditional Vue key modifier would break Tab focus
   order out of the chat box.  In both frontends Tab completes a bare
   `/prefix` to the first matching command's name (aliases match too) plus a
   trailing space, so the next keystroke starts its arguments, and it leaves
   the caret at the end of the completed text; that is the composer's
   completion, not the list's, and it covers command names only (verbs and
   argument values are out of scope).  A Tab pressed with Shift, Alt, Ctrl or
   Meta held is not intercepted (the web handler returns without calling
   `preventDefault`), so modifier+Tab keeps native focus navigation.
* Backend: `chat_core` recognises a known leading-`/` graph command; the
  graph command node (a conditional edge right after `Initializing`) resolves,
  dispatches to the app registry, mutates state, sets `message_for_user`, and
  emits `inspect` events for provenance.  Commands skip guard/mode/planner.
  A handler may set `GraphCommandResult.route` to **hand off** to another node
  (written to the transient `command_route`; a conditional edge after the
  command node maps the label, `""` -> `END`), so a workflow command can run
  further nodes before the run ends.  See `system/graph-routing.md`.

## Command node

The command node is the user-facing counterpart of the tool picker/caller:
an app-built `CommandRegistry` (handlers with access to that app's nodes and
state), a validate/resolve/dispatch step, and `inspect` stream events.  No
separate command log is kept.  A handler may be synchronous or `async` (the
node awaits an awaitable result), so a workflow command can call a model or
tool (e.g. `/compact`); it may also set a `route` to hand off to another node
before the run ends.

Handlers receive a `ParsedCommand`: `CommandNode` calls `handler(state,
resolved)` (`utils_pkg/klea_utils/nodes/command.py`) and `CommandRegistry.dispatch`
calls `command.handler(ctx, resolved)` (`utils_pkg/klea_utils/commands/common.py`),
where `resolved` is the parsed command after subcommand resolution.  Handlers
therefore read `parsed.args`, `parsed.verb` and `parsed.raw_args` directly and
must never stringify the object; the three toggle handlers unwrap it through
`toggles._argument`, which special-cases `ParsedCommand`.  Dispatch-level tests
in `agent_pkg/tests/test_hitl_and_path_check_toggles.py`
(`test_toggle_commands_dispatch_through_the_command_node`) drive `/pathcheck`,
`/pathcheck-stance` and `/hitl` through `CommandNode`, so this seam stays
covered.

## Generic state editor

A session-state command can pause on a ``state_edit`` HITL interrupt to edit
one or more state fields instead of taking them as command arguments.  The
payload is ``{kind: "state_edit", title, description, fields[]}``; each field
has ``key``, ``label``, ``kind`` (``path_list``, ``text``, ``bool`` or
``select``), ``value``, and optional ``help``/``options``/``addable``/
``removable``.  The reply is ``{action: "save", values: {<key>: ...}}`` or a
cancel.  ``klea_utils.commands.state_edit.edit_state_fields()`` wraps
``interrupt()`` and returns the values (or ``None`` on cancel/invalid reply,
fail closed); the command validates and applies them.  Both frontends render
the fields; ``/paths`` is the first user.  The response shape is generic so
later commands can expose more state without a new form.

## Session workspace

Session-scoped file content (uploads and session fetches) lives under the
user data dir, keyed by user and chat:

```
{graph.paths.user_data_dir}/sessions/{user_id}/{chat_id}/
```

It is added to the tool `allowed_dirs` (the path gate) and cleared when the
session is deleted.  Discovery (`discovery_persistent`) references the
stored files.  Uploads are user-provided and not regenerable, hence the
data dir rather than the cache dir (cache holds regenerable/derived data:
catalog, UA list, ingestion, DOI).

## Catalogue

Two sources are merged by each frontend: the **server catalogue** served by
`GET /commands`, and the **client commands** each frontend defines.  A
frontend validates input against the merge and forwards only server commands
to the graph.  Only **implemented** commands are published: a command still
in code as `implemented=False` is filtered out of `GET /commands`, `/help`,
and the menu (`CommandRegistry.available`).

### Server catalogue (`GET /commands`)

| command | klass | persists | while_streaming | summary |
|---|---|---|---|---|
| `/mode [general\|scientific]` | session-state | checkpoint | block | show or set the operating mode |
| `/access [read_only\|full]` | session-state | checkpoint | block | show or set the tool access level |
| `/cwd [path]` | session-state | checkpoint | block | show or set the session project root |
| `/paths [list\|add <dir>\|remove <path>]` | session-state | checkpoint | block | show or manage session path approvals |
| `/mcp [list\|enable <server>\|disable <server>]` | session-state | checkpoint | block | list configured MCP servers and their tools, or switch a server on/off for this chat |
| `/compact` | workflow | checkpoint | block | summarise and shorten the conversation memory |
| `/init` | workflow | message | block | generate project guidance (`AGENTS.md`) |
| `/skills [list\|load <name>\|unload <name>\|clear]` | session-state | checkpoint | block | list, load, unload, or clear session skills |
| `/plan [markdown\|mermaid] [path]` | session-state | none | block | export the current plan as Markdown or as a Mermaid diagram |

Planned server commands (present in code as `implemented=False`, not
published yet): `/file`, `/webfetch`, `/run`.
`/cwd` sets the session project root (the file tools' boundary and default
directory, ADR-0053); it must be an existing directory.  Setting it also
reconciles discovery (`discovery_persistent`) against the new root in the same
turn, so the previous root's `AGENTS.md`/`CLAUDE.md` does not persist.
`/paths` manages the thread-scoped path approvals from ADR-0007: `list` shows
the project root, allowed directories and allowed sensitive files; `add`
requires an existing directory outside the project root; `remove` revokes an
exact directory or sensitive-file approval (the project root changes with
`/cwd`).  A bare `/paths` opens the generic `state_edit` editor with add/remove
controls for directories and remove-only sensitive files.  The pure helpers
live in ``klea_utils.mcp.path_approval``.
`/mcp` (and `/mcp list`) reports the MCP servers configured for this backend
and the tools each exposed at graph setup (issue 226), marking the servers
disabled for this chat.  `/mcp disable <server>` and `/mcp enable <server>`
switch a whole configured server off or on for the chat: they write the
thread-scoped `BaseGraphSchema.disabled_mcp_servers` (the name is matched
case-insensitively, stored as configured).  A disabled server's tools are
hidden from the Planner and the picker and refused at dispatch (see
`mcp-permissions.md`); its process keeps running in the chat's MCP client.
Single tools are not toggled (use the config tags), and runtime add/remove of
servers is a later slice.  Access modes (`/access`) stay separate: both filters
apply, so `/access` still filters read_only vs full over the enabled servers.
`/compact` is registered only when conversation memory is enabled (it
hands off to the compaction node); it forces a summarisation past the automatic
threshold and reports the outcome in the inspection pane.  `/init` is a
workflow command that hands off *back into the normal path* with a
synthesised query, so the ordinary planner/tool loop explores the project and
writes `AGENTS.md` (a deliberately cheap first cut; see the backlog for a
dedicated init node).
`/plan` exports the current plan for reading outside the chat, so a plan can
be reviewed, diffed or attached to a report.  A bare `/plan` reports whether a
plan exists and how many steps it holds.  The two verbs write a file into the
session project root (the process working directory when the state carries no
project root) by default, named `<chat-name>-plan.md` (Markdown) and
`<chat-name>-plan.mmd` (Mermaid), where `<chat-name>` is the chat name `/export`
uses (the server chat title, falling back to the chat id and then
`klea-session`); an explicit `path` argument overrides that location.  This is the same location
`/export` writes to (the TUI writes `<slug>.md` in the client's working
directory, while the web `/export` is a browser download); a
missing or empty plan is reported instead of writing an empty file, an unknown
verb is rejected with a usage message, and an unwritable path is reported
rather than raised.  The Markdown export is authoritative: it carries the goal,
every step's number, status and success criteria, the dependencies and the plan
history.  Each step renders as a `### Step N: summary` heading with metadata
bullets (`Kind`, `Status`, `Depends on`, `Suggested tools`), an optional
`Needs input` list, a collapsed `<details>` block for `details`, and a
`#### Success criteria` section.  In scientific mode the step also carries a
`#### Evidence` block (required flag, requirement reason, domain, attempt count
and numbered attempts, capped at five with an overflow line; each attempt also
renders its bounded retrieved hits with file name, headings and bounded passage
text, up to 3 hits at 600 characters each including the truncation marker) and a
`#### Claims` block (one numbered claim sub-block with domain/file/headings,
verdict, origin, optional cited step and user attribution, reason and a
blockquoted quote; capped at ten with an overflow line).  Interpolated values
are whitespace-collapsed and Markdown/HTML-escaped, long claim, quote, reason
and query text is truncated, both blocks are omitted when absent so general-mode
output is unchanged, and any records keyed to no current plan step are listed
under a trailing `## Evidence and claims not tied to a current step` heading.
The Mermaid export is unchanged: a concise,
cross-referenced overview of the same
plan -- one node per step, an edge per `depends_on` entry, status `classDef`
classes and node summaries truncated to 60 characters -- and names the Markdown
file in a `%%` comment, so the two are read together.
The attachment trio (`/file`, `/upload`, `/webfetch`) plus the session
workspace is **deferred pending a use-case decision** -- see the backlog for
the options (convert-to-workspace vs ingest-and-retrieve vs in-prompt).

### Client commands (frontend-owned)

Each frontend defines these; the backend does not know them.  Only
implemented commands are registered (and so rendered in the ``/``-menu).

| command | klass | capabilities | summary |
|---|---|---|---|
| `/help [cmd]` | ui | - | list commands, or detail one |
| `/new` | ui | - | start a new session |
| `/rename <name>` | ui | - | rename the current session |
| `/model` | ui | - | open the model and API-key configuration |
| `/export` | ui | - | export the session transcript as Markdown (web: browser download; TUI: writes `<slug>.md` in the client's working directory) |
| `/sessions [list\|switch\|delete <n\|id>]` | ui | - | list, switch, or delete sessions |
| `/stores [list\|remove <store>\|enable <store>\|clear\|<path>]` | ui | - | list this chat's configured stores, remove or re-enable one for the session, or set or clear its configuration file |
| `/exit` | ui | - | stop the frontend (web: stop runs, then shut the server; TUI: stop the run, then quit) |

Planned client commands (not registered yet): `/upload`.

Notes:

* Like `klea headless`, `klea list-sessions` is a non-interactive client
  rather than a `/` command: it prints the server's chats, newest first, one
  block per session, and takes `--limit`/`-n`, `--json` and `--no-preview`.
  Each block is a `* <chat_id> | <last used> | <title>` header (the title
  field and its `|` dropped when empty) with the server's stored first-query
  preview (already truncated to `CHAT_PREVIEW_MAX_CHARS`) quoted on `> `
  lines and closed by a lone `>`; an absent preview or `--no-preview` prints
  the header line only, blocks are separated by one blank line, and `--json`
  still prints the `chat_id` / `title` / `updated_at` / `preview` array.  The
  printed chat id is what `--resume` takes, and the newest entry is the
  `--continue` target.
* `/file` reads a **backend** path; `/upload` brings a **client** file to
  the backend; `/webfetch` fetches a URL server-side.  All three feed
  session discovery.  `/file` works directly in the common local
  `klea web` case and for backend files.
* `/run` executes server-side through `run_command` (permission gate +
  timeout + audit).  A client-side `/runlocal` is **omitted**: the browser
  cannot run a shell, it would bypass the gate, and the terminal REPL is
  being replaced.
* `/mode`/`/access`/`/cwd` change checkpointed graph state; the UI selectors
  dispatch the same command so there is one path.
* Mode switching is one-way within a session (ADR-0030 invariant 5).  A
  `/mode scientific` on a session already locked to general mode is **refused**:
  the command reports the stable code `mode_upgrade_refused` with a fixed
  message (the refusal code appears in the command's `inspect` event details)
  and writes no `Mode`.  The explicit downgrade `/mode general` from scientific
  mode is **allowed**: it records its reason on `Mode.note` and leaves earlier
  `claim_verification` records and scientific labels untouched.
* `/exit` is `while_streaming: allow`: it stops any active run itself before
  exiting (the web shuts the NiceGUI server down and best-effort closes the
  tab; the TUI stops the worker and cancels server-side, then quits).  The web
  header's exit button runs the same action but confirms first.
* `/stores` is TUI-only: a bare `/stores` or `/stores list` lists the resolved
  stores configuration with domain descriptions; `/stores remove <store>` and
  `/stores enable <store>` toggle one configured store for the session
  (idempotent, accepting `<domain>/<store>` or a unique bare store name, and
  never editing the JSON file); `/stores clear` or a new `/stores <path>` resets
  the session's disabled list.
* Custom `/prompt` commands (opencode-style templates) expand to a normal
  query and persist normally.  `/skills` is implemented per
  `adr/0063-skills-loading-and-discovery.md`: it is a server-side
  `session-state` command (`persists: checkpoint`, `while_streaming: block`)
  that makes no model call.  `list` reports the available skills from their
  `name`/`description` metadata only, without reading a body; `load` reads
  one body on demand (`utils_pkg/klea_utils/skills/loading.py`; see
  `system/skills.md`); `unload` drops one and `clear` drops them all.  The
  loaded bodies are session `discovery_persistent` items, discovered over
  precedence-ordered scopes (project over user over system), with a cap on
  how many may be loaded and a bound on each body.  Because a user- or
  system-scope skill is outside the project root and not version-controlled
  with it, treat a loaded body as less trusted than the project's own files.
* A leading `//` is not a command (the frontend and backend both treat it as
  ordinary text and send it as-is); a true single-slash escape is deferred
  since both sides must agree on it.

## Operator configuration

A deployment can disable session commands via the app config
(``general.commands.disabled``, ADR-0047):

```json
{"general": {"commands": {"disabled": ["run", "cwd"]}}}
```

A disabled command is not registered, so it is neither published by
``GET /commands`` nor runnable (a direct call is treated as unknown).  Names
are canonical (lower-case, without the leading slash).

## Pointers

* Decision: `adr/0047-session-command-framework.md`.
* Routing mechanism (why the handoff uses a conditional edge, not
  LangGraph `Command(goto=...)`): `system/graph-routing.md`.
* Tool picker/caller pattern: `klea_utils/nodes/tools_picker.py`,
  `klea_utils/nodes/tools_caller.py`; dynamic schema
  `klea_utils/mcp/call_schema.py`.
* Stream events: `system/streams.md` (ADR-0040).
* Path gate and workspace boundary: `system/mcp-permissions.md`,
  `system/file-tools.md`.

## Session commands: path checking and HITL

- `/pathcheck <strict|declared|off>` sets the session field `path_check_mode`.
  Accepted values: `strict`, `declared`, `off`. Default: `strict`.
  The mode argument is required: with no argument the command replies with a
  usage error and changes nothing.

- `/pathcheck-stance <deny|allow>` sets the session field `path_check_stance`.
  Accepted values: `deny`, `allow`. Default: `deny`.
  The stance argument is required: with no argument the command replies with a
  usage error and changes nothing.

- `/hitl <on|off>` sets the session field `hitl_enabled`.
  Accepted values: `on`, `off`. Default: `on` (HITL enabled).
  The on/off argument is required: with no argument the command replies with a
  usage error and changes nothing.

### Argument handling

The command node invokes these handlers with the parsed command
(`ParsedCommand`).  The shared `_argument` helper in
`utils_pkg/klea_utils/commands/toggles.py` unwraps it and returns the first
positional argument, so the parser receives the bare value word (`strict`,
`declared`, `off`, `deny`, `allow`, `on` or `off`), never the command object's
repr.  Extra tokens after the first are ignored.

### Both frontends, one catalogue

These three commands are published through the server's ``GET /commands``
catalogue and offered identically by the web UI and the TUI: neither client
registers them itself, so ``/pathcheck``, ``/pathcheck-stance`` and ``/hitl``
appear in both ``/`` menus and behave the same way.  A command sent from either
frontend is forwarded to the graph and runs there, exactly like ``/mode`` and
``/access``.

### Headless equivalents

A non-interactive run can fix the same values up front instead of typing the
commands: ``klea headless`` accepts ``--path-check``, ``--path-check-stance``
and ``--hitl`` / ``--no-hitl``.  Like the other frontends, ``headless`` is a
client: the flags are validated and exported before the spawn attempt, so they
configure only a server it spawns itself -- an already-running or remote server
keeps its own configuration (a process-level ceiling always wins over session
state).  With HITL on the run stops at the first ask, prints the payload and
exits 1 with the checkpoint left paused for another client; ``--no-hitl`` is
the setting that lets an unattended run complete, paired with
``--path-check-stance`` for how an unapproved detected path is treated.

### Ceiling conflict

If a process-level environment variable or a serve flag has already fixed a
value (a ceiling), the command refuses to loosen it: the request is rejected
and the command reports the conflict rather than overriding the ceiling.
