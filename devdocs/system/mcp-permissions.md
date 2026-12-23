# MCP tool permissions: current state, limits, and options

Status: design note.  The client-side per-path gate, the interactive
allow-now / allow-session / deny approval loop (including the sensitive-file
second round), and the annotation-driven tool access level are implemented
(ADR-0007 update 2026-10-08).  Updates to this note should be reflected in
the permission layer as it evolves.

Last updated: 2026-10-22 (path approval asks show the paths covered by a
directory approval and clean shell operators; `/paths` manages thread-scoped
approvals; layered path discovery, interactive approval, and the
sensitive-file second round at ADR-0007; invocation axis / tool access level
at ADR-0037).  Update: the heuristic value tier is strict (anchored prefixes,
`file:` URIs and drive letters only), the approval payload gained
`confidence_reason` and preview offset/length fields.

See also `file-tools.md` for the file-tool text/binary/encoding contract and
the `read_file` paging contract, which sit on top of this boundary.

## Current state

`klea_utils.mcp.tool_impls.permission` provides the boundary helpers
(`permitted_roots`, `resolve_path`, `path_is_allowed`, and
`check_path_access`).  **The tool implementations no longer check the
boundary themselves** (ADR-0007 update 2026-10-08): `check_path_access` and
`checkpaths` are Klea conventions, not MCP, so per-tool copies added no
portable guarantee and had to be kept in sync with the client gate.  The
helpers are used by the client-side gate; `download_file_to_cache` and the
sandboxed tools remain self-contained with their own boundary.

The single enforcement point is the pre-dispatch gate in
`klea_utils.mcp.dispatch.dispatch_tool_calls`, built on
`klea_utils.mcp.path_detect.detect_path_requests` (see below) and an optional
`permission_resolver`:

- **Client-side (pre-dispatch):** every call's paths are detected before it
  reaches the MCP server.  With a `permission_resolver` the run pauses for
  the user's per-path *allow now* / *allow for session* / *deny* decision
  (ADR-0007 update 2026-10-08), or *not a path* to dismiss a guessed false
  positive for this dispatch (ADR-0007 update 2026-10-14), via the shared
  HITL interrupt (ADR-0046); a request left unapproved blocks the call -- it
  never reaches the server and becomes a synthetic, non-halting error result
  so the LLM can adapt.  With no resolver, every outside path is denied (the
  pre-ADR-0007 behaviour).  The ask shows the full target path (`path`) and,
  separately, the session approval directory (`directory`) when it differs; a
  long pathological value is middle-truncated for display with an omission
  marker (`path_display`/`directory_display`).  It also shows the tool call
  context (`tool: argument = argument_preview (confidence)`), the detected
  token when distinct, and the discovery source.  Full path/directory values
  remain the decision keys; previews are display-only.  The ask also carries
  `confidence_reason` (why the path was discovered: declared by the tool,
  picker, path-like argument name, or heuristic value match) and the preview
  geometry that locates the detected token inside `argument_preview`:
  `preview_token_start`/`preview_token_end` (character offsets),
  `preview_omitted_before`/`preview_omitted_after` (characters elided at each
  end), `argument_length` (the full argument value's length) and `token_line`
  (the 1-based line the token sits on).  Because discovery normalises a token
  before it is recorded, the window may instead centre on a recovered fragment
  of it -- the stripped token, then its basename when the longer forms do not
  occur in the value (see `path_detect._recover_anchor`) -- so a normalised
  token is not hidden inside a plain middle truncation.  The ask can also carry
  display-only
  plan-step context so the user sees the work each path serves: each request
  item has a `steps` list of `{step_number, summary}` entries (the plan steps
  the dispatching call was bound for), and the payload hoists a de-duplicated,
  step-number-ordered `steps` list of the same shape (empty when no request
  carries one).  The context never contributes to a decision key: decisions
  still key on `path`/`directory`.  Each summary is collapsed to a single
  line and cut to 160 characters with an ASCII `...`, and at most 8 step
  entries are carried (`MAX_STEP_REFS`), so a pathological plan cannot flood
  the ask.

  Both frontends present the ask grouped by plan step: the requested paths are
  shown under a `Step N: summary` heading for the step they serve, in ascending
  step order, so the work each path is wanted for is visible next to that path.
  That step line is set off by a blank line and rendered in bold, so it reads as
  a header rather than as part of the path list.  A summary that would overflow
  wraps onto at most two lines of 76 characters and is cut with an ASCII `...`
  (the web form keeps those breaks with `whitespace-pre-line`), so a
  pathological step summary cannot push the paths off the panel.
  Beneath its heading each group carries one muted coverage line -- `3 paths: 2
  outside the project, 1 sensitive` -- counting the group's requests by `kind`:
  the noun is singular for one path, a zero-count category is dropped, and a
  request with no `kind` falls into a trailing `unknown` bucket only when that
  count is non-zero.
  A request that serves several steps is placed under its lowest step number,
  and its group gains a single bounded `Also serves step N` line listing the
  further steps, unioned across the group, sorted and de-duplicated, so several
  multi-step requests read as one line beneath the heading rather than one hint
  per row; the per-path rows keep their payload order, their 1-based display
  number and their `path`/`directory` decision key.  The web form draws a
  divider (`ui.separator()`) between adjacent step groups, and neither before
  the first group nor after the last, so the groups read as separate blocks;
  the terminal panel already rules between request blocks.  A sticky heading
  was deliberately not implemented: it would need per-scroll reflow inside a
  panel that must keep a fixed height, so the heading stays inline with its
  group.  Requests that carry no step context follow
  in a trailing `Other paths` bucket, shown only when at least one request
  carries step context.  The grouping adds no new bound: each heading summary
  is the same collapsed, 160-character-capped text, and the hoisted list
  carries at most 8 entries (`MAX_STEP_REFS`), so a pathological plan cannot
  flood the ask.

  With no per-request step context the ask keeps its previous flat layout: the
  paths are listed unheadered, and any step context hoisted onto the ask alone
  (an older checkpoint, or a plan-less run such as Klea RAG) is rendered as one
  `Step N: summary` line before the rows.  An ask with no step context at all
  is unchanged.
  *not a path* is offered
  only for a `guess`-tier value and keeps no memory (a genuine path is never
  silently ungated); `session` remains available for guesses because a
  third-party server may have no declared/expected path.  The gate runs in the
  shared `ToolsCallerNode`
  (`klea_utils/nodes/tools_caller.py`) used by both Klea Agent and Klea RAG;
  the agent opts into `permission_policy="ask"`, RAG keeps `"deny"`.  A
  resolved ask is also emitted as an `inspect` entry (heading "Path
  permission": the requested keys, full path/directory, bounded previews,
  tool/argument/confidence/source, and the resolution) so the inspection pane
  keeps an audit of the decision after the chat form is gone.  The transcript
  renders the four outcomes distinctly
  (`Allowed once`, `Allowed for session`, `Denied`, `Not a path`), so a
  dismissed guess is never shown as a denial.

The boundary is the **session project root** (`BaseGraphSchema.project_root`,
ADR-0053), set with `/cwd`.  When it is unset, the current run's **client cwd**
from a loopback TUI is used (ADR-0055), else the API server's working
directory.  This fallback is runtime context, not persisted state.  Before
detection and dispatch, relative path arguments are resolved to absolute
against it (`klea_utils.mcp.path_detect.resolve_path_arguments`), so path
semantics do not depend on the tool subprocess's own cwd.  Declared
`checkpaths` are always resolved; other arguments are resolved heuristically
when the argument name is path-ish and the value is a single-token,
non-URL/flag/glob string (shell command strings are never rewritten).

### Layered path discovery

`klea_utils.mcp.path_detect.detect_path_requests` is the client-side
discovery function the gate uses to decide which paths a call would touch.
It unions, per call, three confidence tiers:

- `declared` -- the tool's declared `checkpaths` argument values;
- `expected` -- paths the binder/picker declared for the call;
- `guess` -- heuristic: path-ish argument names, plus path-like values.
  A value is only considered when it is *anchored*: it begins with `/`, `~`,
  a drive letter (`C:`), or `file:` (a `file:` URI is unwrapped to its path).
  Only command-like argument names (such as `command`) are split by the
  platform-aware tokeniser that honours POSIX quoting and Windows backslash
  paths.  A non-command value is never shell-split: a multi-line value, a
  value longer than `MAX_VALUE_SCAN_CHARS`, or prose containing `/` (for
  example `and/or`, a relative `src/main.py`, or an `https://` URL) is
  skipped, so a file body passed as `content`/`new_string` is not reported as
  paths.  Non-`file` URLs, flags, operators and pure globs are skipped in both
  modes.  This strict value tier is the only change to the tiers: `declared`
  (`checkpaths`), `expected` (picker) and `name:` (path-like argument name)
  discovery remain permissive and unchanged.

Only paths that resolve outside `project_root` plus any session-approved
`allowed_dirs` become requests; they are de-duplicated by resolved directory,
keeping the strongest tier, and sorted.  Each request carries its tier and
source so the approval prompt can show a guess differently from a declared
path.  It also carries a bounded, token-centred `argument_preview` of the full
argument value; the UI shows the full resolved path when short, or a
middle-truncated preview with an omission marker when pathological, while the
full values remain available as the decision keys.  A bare `/` guessed from a
shell command is still a request (the gate is deliberately defensive): the
command context and the `not a path` option let the user judge or dismiss it.
Discovery is advisory (a tool can ignore its arguments and touch any
path at runtime); OS sandboxing remains the only hard boundary.

### Sensitive files (second round)

Paths that resolve *inside* a permitted root are normally allowed.  When the
agent asks (a resolver is present), a second round flags credential-bearing
files via `klea_utils.mcp.sensitive.is_sensitive` -- env files, private keys,
cloud config, and the `KLEA_SENSITIVE_PATTERNS` extras.  These become
`sensitive` requests, approved per *file* (persisted in
`BaseGraphSchema.allowed_files`), unlike `outside` requests (per directory).
It is best-effort: a renamed secret, a secret inline in source, or a
directory scan can slip past a filename matcher, and approval is consent, not
redaction of what reaches the model.

### Managing session approvals

`/paths` (ADR-0047) is the user-facing management surface for the
thread-scoped approvals described above.  A bare `/paths` opens the generic
`state_edit` HITL editor with the current `allowed_dirs` (add/remove) and
`allowed_files` (remove-only); `/paths list` prints the same information;
`/paths add <dir>` and `/paths remove <path>` are direct mutations.  Directory
additions must exist and be outside the project root; removing the project
root is refused (use `/cwd`), and a path covered by an approved directory is
reported as such rather than removed individually.  The pure helpers
(`normalise_directory`, `normalise_allowed_dirs`,
`normalise_allowed_files`, `find_covering_dir`, `format_allowed_paths`, ...)
live in `klea_utils.mcp.path_approval`.  The approvals remain session-scoped:
the cross-thread/global allowlist is still a backlog item.

The permission ask also lists every distinct path covered by a directory
approval (`covered_paths`/`covered_paths_display`) so one session approval is
transparent, and shell-command tokens are split with shlex punctuation mode so
operators such as `;`, `&&` and `|` are not shown as part of a path.  Its
per-path and top-level `steps` context (`{step_number, summary}`, bounded as
described above) shows what plan work each path serves; it is display-only and
absent when the run has no plan.

```mermaid
flowchart TD
    LLM[LLM binds planned tool call] --> Picker[ToolCallBinder / ToolsPicker]
    Picker --> Caller[ToolsCallerNode]
    Caller --> PreCheck{"detect_path_requests\n(outside / sensitive?)"}
    PreCheck -- none / approved --> Server[MCP server]
    PreCheck -- denied / unapproved --> Synth1[Synthetic error\nnever reaches server]
    PreCheck -- "outside or sensitive + ask" --> Approval["interrupt (per path):\nallow now / session / deny\n(+ not a path for a guess)"]
    Approval --> PreCheck
    Server --> Exec[Execute]
```

## Declaring which arguments are paths

Tool authors mark path arguments declaratively on `ToolInfo`:

```python
@tool_meta(ToolInfo(..., checkpaths=["path"]))
async def list_files(path: str, ...): ...
```

`register_tools` folds `checkpaths` into the tool's `meta` dict, which
travels to clients on the MCP Tool's `_meta` field.  The client-side gate
reads it; the tool implementation no longer checks the boundary itself
(ADR-0007 update 2026-10-08).  `checkpaths` is the deterministic discovery
tier; the gate also covers tools that declare none (heuristics).  Tools with
their own containment (e.g. `download_file_to_cache`, the sandboxed code
execution tools) are not marked: their boundary is their own cache/sandbox,
not the project root.

A read-only retrieval tool can legitimately declare no `checkpaths`:
`search_stores` (the bundled store-search tool) reads only the deployment's
configured stores -- Chroma folders, Qdrant/PGVector URLs and pickled BM25
corpora named in the stores configuration file -- and its arguments are a
query string, a domain name, a mode, `top_k`, a rerank flag, a metadata filter
and a character budget, none of which is a path.  There is therefore nothing
the client gate could resolve against `project_root`, and its store locations
come from server-side configuration the model cannot choose.  It is annotated
`read_only` (and `idempotent`, not `open_world`), so it is available in
`read_only` mode; its boundary is the configured store set, not the project
root.  Marking it `checkpaths` would only produce spurious path requests for
strings that are domains or store URIs.

### Agent-local tools: `activate_skill`

`activate_skill` (`agent_pkg/klea_agent/skill_tool.py`) is the agent's
skill-activation tool (ADR-0063).  It is built into the agent rather than
served over MCP, so its `ToolInfo` carries `server=None`; `/mcp disable` names a configured server, so it cannot hide
this tool.  The tool is classified `read_only=True` / `destructive=False`, so
it is disclosed and permitted at **both** access levels, `read_only`
included, and it fails closed at dispatch like any other tool when it has
been filtered out (for example by a deployment `tool_access` override or a
narrowed suggested-tool set).  It reads only the skill files that discovery
has already validated and resolved (both in `utils_pkg/klea_utils/skills/`;
see `system/skills.md`), so it declares no `checkpaths`: its boundary is the
resolved skill set, not the project root, and its argument is a skill name
rather than a path.

## The invocation axis: tool access levels

Permission has two axes (ADR-0007): *may this tool be invoked?* and *may
it touch path X?*.  The `checkpaths` declaration above handles the second;
the first is the **tool access level** (ADR-0037).

`klea_utils.mcp.access` provides
`AccessLevel = Literal["read_only", "full"]`, the default `full`, and the
helpers `tool_permits` / `filter_tools_info` / `check_tool_access`.  The
level is carried on the shared `BaseGraphSchema.access_level` (ADR-0032);
the agent defaults to `full`, RAG is fixed at `read_only` (it retrieves
and must never mutate).

A tool is classified from its MCP `ToolAnnotations` (`readOnlyHint` /
`destructiveHint`, ADR-0004), which `BaseLangGraph._build_tools_info`
copies onto `ToolInfo`.  In `read_only`, a tool is permitted only when it
is explicitly `read_only` and not `destructive`; a tool with no
annotation fails closed.  Enforcement mirrors the path gate:

- **Disclosure:** the Planner and `ToolCallBinder`/`ToolsPicker` filter
  `tools_info` by the level, so disallowed tools are never shown to the model.
  The agent's binder narrows the set further to the current group's
  `suggested_tools`, and the Planner validates each step's tools against the
  disclosed set, so an unknown or access-filtered tool (or any tool step when
  no tools are available) is rejected and retried before it reaches the binder
  or picker.
- **Dispatch:** `dispatch_tool_calls` rejects a disallowed call with the
  same synthetic `is_error` result used for a `checkpaths` denial, before
  it reaches the server.

A chat can also switch a whole MCP server off with `/mcp disable <server>`
(issue 226).  The list lives on the thread-scoped
`BaseGraphSchema.disabled_mcp_servers`, and each tool's server is recorded on
`ToolInfo.server` when `_build_tools_info` builds the catalogue (the
`{server}_` name prefix with several servers, else the only server).  It is
enforced like the access level: `filter_tools_info` drops the disabled
servers' tools from the Planner and picker disclosure, and
`dispatch_tool_calls` refuses a call to one of them
(`check_server_enabled`), also when the path-check mode is `off`.  This is a
per-chat convenience, not a security boundary: the server process still runs.

A deployment can override a tool's classification through the per-tool
`general.tool_access` map (`ToolAccessOverride`: `read_only` /
`destructive`), for tools whose server does not annotate.  Precedence is
`tool_access` override > annotation > fail-closed; the map is applied when
`ToolInfo` is built, so disclosure and dispatch agree.

Annotations are self-reported hints (`mcp.types.ToolAnnotations`): they are
authoritative for Klea-authored/trusted servers and advisory for
third-party ones.  The access level is a least-privilege rail, **not** a
boundary against a malicious server; only OS sandboxing (layer 3 below) is.
See `../adr/0037-tool-access-levels.md` for the trust model and the
deferred roadmap (consent loop, sandbox-by-default, curated servers,
credential scoping).

Command execution (`run_command`, ADR-0038) is a special case.  It is
`destructive`/`open_world`, so it is full-mode only, and its optional
`working_directory` argument is checked like any other path -- but that check
is **advisory** here: a shell command can ignore its working directory and
touch any path, process, or host the server can reach.  OS sandboxing
(layer 3) is the only boundary for command execution; the path argument is a
convenience, not confinement.

## Root guard and call limits

Two cross-cutting guards protect Klea-authored tools (ADR-0038):

- **Root guard.**  `klea_utils.mcp.registry.register_tools` wraps every
  Klea-authored tool (bundled and NeuroML servers) so it refuses to execute
  when the server process has root privileges (effective uid 0), returning a
  non-halting error.  The override is the process environment variable
  `KLEA_ALLOW_ROOT_TOOLS` (truthy: `1`/`true`/`yes`/`on`).  `register_tools`
  and `BaseLangGraph.setup()` log a startup warning when running as root.
  Third-party MCP servers do not use `register_tools` and are not covered;
  their privileges are the operator's choice.
- **Per-call timeout backstop.**
  `klea_utils.mcp.dispatch.dispatch_tool_calls` passes a wall-clock timeout to
  `call_tool`, so a hung tool returns a non-halting time-out error instead of
  stalling the graph.  Default 900 s, overridable via the process environment
  variable `KLEA_TOOL_CALL_TIMEOUT` (`0` disables).  Individual tools should
  still enforce their own, tighter timeouts; `run_command` has its own ceiling
  in `KLEA_RUN_COMMAND_MAX_TIMEOUT`.

Both are process environment variables (like `KLEA_LOG_LEVEL`), so they must
be exported to the app/server process; env-file-only values do not propagate
to spawned MCP server subprocesses.

## Converted-document cache budget

`read_file` caches the converted text of document formats (HTML, office
documents, PDF, EPUB, CSV), so paging a large document converts it only once.
That cache is bounded by an entry count (16 documents) and by a total
converted-bytes budget:

- **Default.** 128 MiB of converted text.
- **Override.** The process environment variable `KLEA_READ_FILE_CACHE_MB`,
an  integer number of MiB.  An invalid or negative value is logged and the
  default is used instead.
- **Per-entry cap.** A single converted document larger than 16 MiB is not
  cached at all (it is still returned, just re-converted on every read), so
  one huge conversion cannot evict everything else.
- **Scope.** The budget applies per bundled MCP subprocess (that is, per
  frontend session), not across sessions.

`KLEA_READ_FILE_CACHE_MB` is a process environment variable like the guards
above, so it must be exported to the app/server process; env-file-only values
do not propagate to spawned MCP server subprocesses.

## Standardised tool call state

Both Klea Agent and Klea RAG use the shared `ToolCallSchema` /
`ToolCallsSchema` from `klea_utils.mcp.schemas` and the same state fields:

- `tool_calls: list[ToolCallSchema]` -- bound calls (written by the shared
  `ToolsPicker`, or the agent's `ToolCallBinder` subclass).
- `tool_results: list[CallToolResult]` -- results (written by the shared
  `ToolsCallerNode`).

The shared picker/binder and caller nodes are configured per app (prompt
directory, `model_role`); the agent additionally passes a `post_dispatch`
callback to mark its per-plan-step status.

## Network safety (SSRF) for outbound tools

Outbound HTTP tools (`web_fetch`, `download_file`) share an SSRF guard in
`klea_utils.mcp.tool_impls.ssrf` (`check_ssrf`, `is_private_or_reserved`):
requests to loopback, private, link-local, reserved, or multicast
addresses are refused unless the caller passes `allow_internal_hosts=True`.

`web_search` is not an SSRF surface: it POSTs to a fixed set of provider hosts
(Tavily/Exa/Parallel/Firecrawl hosted MCP, or the Brave/Serper REST APIs) and
returns result URLs as data without dereferencing them, so fetching a result
remains `web_fetch`'s job (with its SSRF guard).  See ADR-0048.

`search_papers` (`klea_utils.mcp.tool_impls.papers`) does not use the guard:
it only calls fixed public scholarly API hosts (OpenAlex, Crossref, Semantic
Scholar, Europe PMC, PubMed, arXiv) and the model cannot choose the URL.  It is
annotated read-only (and open world), so it is available in `read_only` mode.

Known best-effort limitation (accepted for now): the guard checks only the
*initial* URL.  An httpx client that follows redirects
(`follow_redirects=True`) could still be redirected onto an internal host
after the check.  If this ever needs hardening, follow redirects manually
and re-check each hop.

## The author-side limit

The in-tool check only protects tools we write.  A third-party MCP server
runs its own code with its own privileges; Klea cannot inspect or bound
the paths it touches.  For servers we do not author there is no way to
enforce path-level permissions from inside the tool.

## What opencode does (external MCP tools)

Reference: the opencode repository
(https://github.com/anomalyco/opencode, checked out around 2026-08).

opencode does *not* inspect tool arguments.  Instead it applies a
client-side, per-tool-call permission policy that works for any server:

- Every external MCP tool is wrapped so its execution first runs a
  permission request keyed on the tool name (`server_tool`), see
  `packages/opencode/src/session/tools.ts` (around the
  `ctx.ask({ permission: key, ... })` call).
- The ruleset matches permission rules (allow / deny / ask) against the
  tool name, with wildcards (`tool-server_*`).  The default action when no
  rule matches is `ask`: an interactive user prompt with "once" and
  "always" replies.  "always" is remembered as an allow-rule for the
  session.  See `packages/opencode/src/permission/index.ts`.
- MCP tools denied by config are hidden from the model entirely
  (visibility filtering), so the system prompt only advertises allowed
  tools.

Key consequence: opencode's gate is *"may this tool be invoked at all"*,
never *"may it touch path X"*.  The user's approval is only as informed as
the tool description and their own understanding of the server.  A user
who approves a filesystem tool has granted it access to whatever paths the
server process can reach, and "always" turns one careless approval into a
session-wide pass.  The prompt is a consent mechanism, not a path
confinement guarantee.

## Implemented layers for Klea

This document is a system-level contract, not an ADR.  The trust model is
as built:

1. **Client-side: pre-dispatch tool-call gate** -- evaluated at the call
   site before dispatching to the MCP server, the single path enforcement
   point.  The shared `ToolsCallerNode` gates calls through
   `dispatch_tool_calls` + `detect_path_requests` (declared `checkpaths`,
   binder/picker-declared paths, and heuristics), denying out-of-boundary paths
   before they reach the server.  With a `permission_resolver` it pauses for
   the interactive per-path *allow now* / *allow for session* / *deny* loop
   (ADR-0007 update 2026-10-08).  The *invocation* half (tool access level)
   is implemented (ADR-0037): `dispatch_tool_calls` rejects calls to tools
   disallowed by the state's `read_only | full` level, derived from the MCP
   annotations.  The path gate covers any tool Klea invokes, even those that
   declare no `checkpaths` (via heuristics); the invocation gate needs
   annotations, so a third-party server that declares none is not
   invocation-gated.

   The author-side in-tool checks (formerly layer 1) were **removed**
   (ADR-0007 update 2026-10-08): they were a Klea-only, non-portable
   duplicate of this gate.  A direct caller of a bundled server (the
   standalone `klea-mcp` CLI used by a non-Klea client) therefore has no
   path gate; there is no MCP standard that enforces path access.

2. **OS-level sandboxing (orthogonal)** -- run third-party MCP servers
   (or the whole agent) in a container / bubblewrap / chroot with only
   the project directory mounted.  This is the only hard boundary for
   servers Klea does not author.

Implemented posture: the client-side gate + sandboxing advice, trust model
as documented above.  In all cases, connecting to a server means trusting
its author: never connect to a server you do not trust.

See also ``../adr/0007-mcp-permissions.md`` (path layers) and
``../adr/0037-tool-access-levels.md`` (invocation axis / access level) for
the architectural decisions that adopt this posture.

## Path-check modes, stance and precedence

Three session values control the client-side path gate: `path_check_mode`,
`path_check_stance` and `hitl_enabled`.  They are seeded per turn and can be
changed with session commands (see `system/session-commands.md`).

### Modes (`path_check_mode`)

- `strict` (default): all four discovery layers run -- declared `checkpaths`,
  picker-declared paths, path-like argument names, and the value/shell-token
  heuristic.
- `declared`: only the first two layers run.  The path-like-argument-name
  layer and the value/shell heuristic are skipped, so an undeclared argument
  is not inspected.
- `off`: no path checking at all.

`off` disables path *checking* only.  The access gate and path resolution
still run, so a resolved path is still validated against the workspace
boundary.  Because `off` relaxes containment, an operator who selects it must
sandbox the process by other means.

### Stance (`path_check_stance`)

- `deny` (default, fail closed): a call whose detected path is not permitted
  is refused.
- `allow`: the call proceeds.

The stance only bites when HITL is off.  With HITL on, an out-of-root path
raises an approval ask and the stance is not consulted -- the human decides.

### Environment variables and serve flags

- `KLEA_AGENT_PATH_CHECK` fixes the mode.
- `KLEA_AGENT_PATH_CHECK_STANCE` fixes the stance.
- `KLEA_AGENT_HITL` fixes whether HITL is on.

The same values can be fixed with the corresponding serve flags.  A value set
this way is a ceiling.

### Precedence

1. process-level environment variable or serve flag (ceiling)
2. checkpointed session-command value
3. built-in default

A session command that tries to loosen a ceiling is rejected and reports the
conflict rather than overriding it.

The `/pathcheck`, `/pathcheck-stance` and `/hitl` handlers receive the parsed
command from the command node and pass the bare value word (the first
positional argument: `strict|declared|off`, `deny|allow`, `on|off`) to the
parser, not the parsed command's repr.

### Defaults

The defaults fail closed: mode `strict`, stance `deny`, HITL on.  An operator
must opt out of any of them explicitly.
