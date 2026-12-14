# Klea backlog

Consolidated open-work backlog, so deferred items are not lost across dated
session logs (`.agents/`).  Add items here when a session defers something;
remove them when implemented (git log records the work).

Last updated: 2026-12-08.

## Cancellation / concurrency

- Per-thread queueing: today a second same-thread query is rejected with
  HTTP 409 while a run is active (ADR-0043).  A per-thread FIFO that runs
  queued turns after the current one is a possible future UX (opencode
  queues; ChatGPT/Gemini stop-and-disable).  Deferred: adds ordering,
  backpressure, and cancel-interaction complexity.
- Multi-worker deployments: the active-run registry is in-process, so
  cancellation and single-flight only work with one uvicorn worker.  A
  multi-worker setup would need sticky routing or a distributed cancel
  signal.  Not needed at current scale.
- Independent UI sessions across tabs: `app.storage.user` is keyed by the
  NiceGUI session cookie, which is shared across tabs of one browser profile,
  so tabs share a `user_id` (and its chats) rather than getting their own.
  Independent sessions need separate windows/profiles (or incognito).  (Parallel
  chats *within* one page are implemented; see `system/web-ui-testing.md`.)

## Agent general path

- Node prompt drift pass: audit every node prompt against what its node
  actually reads and writes -- the newer scientific nodes included -- so each
  asks the model for exactly what the node consumes.
- Per-node model-role rework (separate deferred task): add a shared
  verifier/evaluator role for `Verifying claims` and `OperationalEvaluator`, a
  shared planner/reasoning role, and narrow `chat`, applied across all nodes in
  one pass.
- Operational evaluator docstring fix:
  `agent_pkg/klea_agent/nodes/operational_evaluator.py:65-66` says scientific
  mode uses a separate verifier "instead of this node"; change it to "in
  addition to", because the evaluator still runs on scientific runs.
- Evaluator batching / cadence: the Evaluator runs after every homogeneous
  runnable batch, so linear `depends_on` chains evaluate one step at a time
  because the evaluator is what resolves the frontier.  Deferred until the
  benchmarking setup can measure evaluator cost against wasted work.  Options:
  (a) Planner discipline (declare only real data dependencies), (b) deferred
  evaluation over N provisionally-completed steps with flushes on failure,
  before write/edit steps, before review gates and at plan end, or (c)
  deterministic pre-checks advancing the frontier with LLM checkpoints.  Do not
  hard-code an N without measurement.  See `.agents/2026-11-03-1530.md`.
- ADR-0041 residual: reasoning steps remain serial (one `ReasoningNode`
  conclusion per round); batching a reasoning prefix into one call (a per-step
  conclusion map) is deferred.
- ADR-0041 measurement: the `parallel_writes` E2E scenario observes a
  two-independent-write batch; a dedicated evaluation-harness case still needs
  the `eval_pkg` harness (below).
- Phase-2 deterministic tool-substitution backstop; planner
  catalogue-membership validation.
- `add_artefact` tool; promote `_slug` / artefact-id derivation to a shared
  helper or `ArtefactSchema`.
- Session-as-invocation / "what next" ADR; cached project explorer.
- Full session export (needs review): a `full` export of the whole
  session/graph state (the transcript plus `artefacts`, plan/observations,
  `discovery`, mode/access and usage), rather than the transcript-only `/export`
  (ADR-0047).  It is server-side -- the state lives in the LangGraph checkpoint
  and only the `context_snapshot` projection is exposed today -- so it needs a
  new endpoint and a serialisation design.  Research whether LangChain/LangGraph
  checkpoint/state serialisation (or replay) can produce it directly.
- Absence handling as a class: bound search escalation when a requested path
  is missing (an agent may reach for `find /`).  `read_file`/`edit_file` now
  report nearby entries on a missing target, and the picker escalates identical
  failed calls, but `run_command` is still not boundary-checked like the file
  tools, so consider a guard; gather a concrete case before coding.
- Answer-node output schema (deferred, unverified): `AnswerFromResults`
  (`agent_pkg/klea_agent/nodes/answer_from_results.py:44`) replies in prose and
  its default fallback is already prose, so its JSON `AnswerSchema` could be
  dropped; a genuine drop must touch the node's
  parse/`_process_output` path, and the claim that schema-constrained output
  costs more tokens is unverified.
- `ReasoningNode` keeps `ReasoningSchema`
  (`agent_pkg/klea_agent/schemas.py:747`,
  `agent_pkg/klea_agent/nodes/reasoning.py:34`): a downstream consumer branches
  on its typed `conclusion` field, so that schema is not droppable.

## Evaluation harness

- Per-run permission boundary (sandbox): the harness binds a run to its own
  `workspace/` through the request's `client_context.cwd`, which is the whole
  isolation it can provide from this repository.  Enforcing what the agent may
  read or write outside it, and mapping a local run workspace onto a remote
  backend, need the backend's own permission boundary and are deferred until
  that boundary is exposed.  See `Starting an evaluation backend` and `The
  per-run workspace` in `../docs/guides/run-an-evaluation.rst` for the
  user-facing recipe: start the backend HITL-free so an out-of-root path is a
  non-halting tool error, and treat the run workspace as the case's assumed
  working directory.
- Untrusted-suite sandboxing, **deferred**: containerise the evaluation
  harness -- run it inside a Docker container -- instead of relying only on
  the per-run `workspace/` cwd boundary above, so an untrusted suite author's
  commands cannot reach the host.  Deferred until the first target suite is
  selected, so the image contents and mounted paths match its needs.

## Tools

- `web_search` configuration: the provider pool uses a fixed default order
  (`tavily`, `exa`, `parallel`, `firecrawl`, then any available keyed
  `brave`/`serper`) and provider keys are read from the process environment.
  A `general.web_search` JSON config (provider order/enable) is not
  implemented because the tool runs in the bundled stdio subprocess, which
  does not receive the app config; it would need `_bundled_server_config()`
  to forward settings (and keys) into the subprocess `env`.  Also deferred:
  an explicit `rank` field and truncating results to `max_results` (Parallel
  ignores the count).  See ADR-0048.
- ADR-0039 deferred items: graph-level read/staleness gate; `apply_patch` /
  multi-edit; per-model edit-format auto-selection; post-edit LSP
  diagnostics/auto-format.
- Offload sync file tools to `asyncio.to_thread` so the tool-call wall-clock
  backstop can fire (one slow/huge edit can otherwise stall the server).
  Precedent: `klea_utils/mcp/tool_impls/ssrf.py:88`.
- Prompt tidy-up: `Planner_system.md` still says "Do not invent tools or
  arbitrary shell commands" (the picker prompt was clarified separately).
- `read_file` byte-offset region reads (Phase 2): Phase 1 (streamed text read,
  done) still scans from byte
  0 to count newlines up to a line `offset`, so a late page costs O(offset) I/O
  even though memory is bounded.  Phase 2 adds true O(page) region reads:
  ripgrep already emits match byte offsets (currently ignored by
  `_parse_record_line`), so grep could return them (the in-house fallback can
  compute them), and `read_file` gains a byte-offset/region mode that `seek()`s.
  Touches both grep backends, the read contract and tests.  Deferred until
  large-file reads prove painful.
- Exact `total_lines` on a truncated forward `read_file` page: not computed,
  because the page stops at the character budget and scanning the rest only to
  count would cost O(file) I/O.  A huge negative offset (`offset=-1000000`)
  forces the backward tail scan to byte 0 and reports the total when the file
  fits within `max_bytes`; a dedicated count mode or cached line count is
  deferred until agents need it often.
- `run_command` whole-tree kill: accepted deferred limitation, not planned.
  The process-group kill (SIGTERM then SIGKILL) drains the group, but a
  descendant that detaches (``setsid``/``setpgid``, e.g. `mock`/
  `systemd-nspawn`) escapes and survives.  A portable whole-tree kill is not
  implemented because reaching a detached descendant would need a
  platform-specific mechanism (cgroup v2 or `PR_SET_CHILD_SUBREAPER` on Linux,
  Job Objects on Windows) or a `psutil`-style recursive walk, which adds a
  dependency and stays racy.  Both callers work without it: a timeout is
  reported and never halts the run.  See ADR-0038 and ADR-0062.
- FastMCP task-based API for tool-call cancellation, **deferred** (investigated
  but not adopted): adopting the MCP tasks extension as the cancellation
  mechanism is deferred because `fastmcp_tasks` is not importable on the
  installed stack (fastmcp 4.2.8 / mcp 2.3.0), the bundled server would need
  `TasksExtension` registered plus `task=True` tools, the Docket `memory://`
  backend is ephemeral and single-process, and task cancellation is
  cooperative, so it adds nothing over the courtesy `notifications/cancelled`
  the MCP SDK client sends on abandon plus the per-call timeout backstop.  See
  `system/fastmcp-task-api.md`.
- `utils_pkg/uv.lock`: the lockfile is neither committed nor listed in
  `.gitignore`, so a local `uv` run leaves it as an untracked leftover in
  `git status`.  Decide once whether to commit it for reproducible installs
  against the `fastmcp>=4` pin or to ignore it, and record the outcome.

## Scientific mode / correctness / evaluation

Tracked in `system/scientific-mode-plan.md` (phased work plan for the remaining ADR-0065 implementation; Phases 0-4 are done, Phases 5-9 open: 5 assurance aggregate, 6 verifier batching, 7 frontend, 8 eval harness, 9 chat verifier).

- Merged per-step evidence record (ADR-0065 follow-up): **done**.  The separate
  per-step evidence keys are replaced by one `step_evidence` entry per
  `step_number` carrying `required`, `reason`, `domain`, `attempts` and a
  nested per-attempt `evidence` list (query, domain, file_name, headings,
  failed).  Assembled in `Retrieving evidence` without changing its LLM output
  schema.
- Requirement-aware evidence readers (refines the Phase 5 assurance bullet
  below): **done**.  Assurance aggregation, the combined cannot-ground ask and
  every presence-based check read the merged record's `required` instead of a
  step's presence in the evidence map, and a step with no record is treated as
  `required` (fail-closed).
- Evidence-state lifecycle -- msgpack registration and task reset: **done**.
  `StepEvidenceRecord` is registered in the msgpack allow-list beside
  `StepEvidence`, and `ResetState._task_reset` clears the merged `step_evidence`
  map at a task boundary, so it no longer leaks across one.
- Retrieval requirement `reason` plus prompt wording: add `reason` to
  `EvidenceStepDecision` and to `RetrievingEvidence_system.md`, and reword the
  required / not-required branches so a compute-from-store step is clearly
  `required` (it currently fits neither branch).
- Verifier -> retriever requirement dispute: **done**.  The carrier is an
  optional `requirement_dispute` string field on the claim-verification record
  (`ClaimVerification`), not a separate top-level transient state key, and not
  `claim_verification[...].reason`, which stays the per-claim explanation.
  `Verifying claims` fills the field on the claims it reclassifies, and the
  verifier prompt's record-field section tells the model when to set it: when
  a step should have supplied a claim but did not, the synthesised no-claim
  record carries the flag (the only record the step has), while a step
  reclassified the other way carries it on the real records it already holds.
  The flag is written per record but read per step: `Retrieving evidence`
  treats a step as disputed when any record in
  `claim_verification[step_number]` carries a non-empty value, taking the
  first non-empty value as the reason, so several claims may flag the same
  step independently.  A step with no records cannot be flagged and keeps the
  fail-closed default of being read as `required`.  `Retrieving evidence`
  clears the flag on consume, when the re-retrieval round reads it, by
  rewriting only the affected steps' record lists with the field blanked and
  touching no verdict, quote, reason or origin, so the guarded `Verifying
  claims` -> `Retrieving evidence` edge fires only while the flag is
  non-empty for a batch step whose merged record `attempts` is below
  `MAX_RETRIEVALS` and cannot refire on a stale flag; otherwise control falls
  through to `Evaluating`.  It allows one reclassification per step in both
  directions (`required` -> `not_required` and `not_required` -> `required`),
  bounded by `MAX_RETRIEVALS` and the round's single combined cannot-ground
  ask.  No new `ResetState._task_reset` line is needed: `claim_verification`
  is already cleared there, so the flag goes with it.
- Phase 7 rendering by requirement classification (extends the Phase 7
  sentence below): bucket the assurance and summary rendering by `required`,
  `not_required` and no-record, so an exempted step renders distinctly from an
  evidence-gap `unverified`.

- Assurance aggregate (ADR-0065, Phase 5 of
  `system/scientific-mode-plan.md`): **done** (2026-12-09).  The pure
  `assurance_from_run` in `agent_pkg/klea_agent/nodes/verifying_claims.py`
  derives the two-valued label from the run's own records, and
  `AnswerUser.execute` (`agent_pkg/klea_agent/nodes/answer_user.py`), the
  last node on every answer path, writes `Mode.assurance = "verified"` when
  the derived label differs from the checkpointed one, preserving
  `requested`, `resolved`, `note` and `general_locked`; the held, refused and
  cancelled terminals still end `unverified`.  A run now reports `verified`
  only when it is scientific with a non-empty record set, every evidence step
  carries a record, no evidence step is a failed-only lookup, and at least one
  `store` claim exists with every `store` claim `verified`.

- Verifier and retrieval batching (ADR-0065, Phase 6 of
  `system/scientific-mode-plan.md`): **done** in `f45e2826`.  `Verifying claims`
  now makes one call over `plan.next_batch(MAX_BATCH_STEPS)` and writes a
  per-step claim map, synthesising an explicit `NO_CLAIM` record for an omitted
  selected step and rejecting a stray record, and `Retrieving evidence` makes
  one per-round decision call (one `EvidenceStepDecision` per step) followed by
  the per-step lookup, cap and combined cannot-ground ask.  Both prompt pairs
  now put the static layout in the system prompt with the dynamic placeholders
  last.

- Sequential per-step lookups (ADR-0065, Phase 6 of
  `system/scientific-mode-plan.md`): accepted deferred limitation.  The
  `Retrieving evidence` round decision is one model call, but the lookups it
  then performs run one after another inside that single node invocation:
  `manager.retrieve` is synchronous, and `BaseLLMNode.execute` applies the
  result through a synchronous `_update_state`.  A round is capped at
  `MAX_BATCH_STEPS` (8) local store queries, so this is not a bottleneck.
  Follow-up: first confirm the vector and BM25 stores support async retrieval,
  then add an async `manager.retrieve` and/or parallelise a round's lookups.
  The `search_stores` MCP tool is currently an async wrapper around the same
  synchronous implementation, so it would benefit from the same work.

- Cannot-ground ask semantics after batching (ADR-0065, Phase 6 of
  `system/scientific-mode-plan.md`): **resolved**.  The combined per-round ask
  is kept: one `needs_input` plan update blocks every capped step of the round.
  Reading only the model-returned records was a deliberate earlier design
  decision, since changed, so a synthesised `NO_CLAIM` record now raises the ask
  when its step's cap is spent and the step is still `pending`, and an unclaimed
  cap-spent step is blocked rather than passing silently.
  Phase 7 must still render a step with no record distinctly from an
  evidence-gap `unverified`.

## Evaluation harness (`eval_pkg`)

The authoritative implementation tracker (agreed decisions, ordered phases,
commit log and resume instructions) is
`devdocs/system/eval-harness-implementation.md`; this section keeps only the
remaining ordered phases and deferred items.

- Scoring-depth follow-ups, **settled**: the expected-output and tool-expectation
  checks are delivered (ADR-0061) and cost accounting is settled (ADR-0058,
  Normalised Token Units).  Also open: the design questions of the
  machine-checkable `criteria` predicate form and the scale-rubric pass
  threshold.  Any future judge must be opt-in, pin and record its model id,
  cache verdicts and be strictly non-gating, under its own ADR.
- Provider credentials are additive only, **accepted**: applying a run's models
  stores one key per provider that needs one and no inverse route exists to
  remove a written credential, so a failed setup path can leave a stored key
  behind.  The override sequence is otherwise all-or-nothing, restoring each
  already overridden role's snapshot model on failure.
- A failed post-marker removal, **accepted**: when the workspace tree cannot be
  removed after the `ARCHIVED` marker has been written, the tree is left behind
  for manual cleanup.  The run is still archived and still resolves, so the
  leftover tree is a known residual, not drift.
- Carve-out retained: process-group kill for case commands.  The harness shares
  the accepted deferred whole-tree-kill limitation recorded above for the agent's
  `run_command`: `subprocess.run`'s timeout kills only the direct child, so a
  descendant that detaches can survive.  Both callers work without a whole-tree
  kill, because the timeout is reported (a failed `command_exit` check for the
  harness, a non-halting error for `run_command`) and never halts the run.  See
  ADR-0038 and ADR-0062.
- Carve-out retained: a case command inherits the harness process environment
  verbatim (there is no `env=`), so a suite author must be trusted and provider
  credentials must not be exported into the harness environment.
- Root `AGENTS.md` corrections, **deferred** (repo documentation, no
  eval-harness code change): the Versioning bullet lists `klea_utils` and
  `klea_rag` as published and `klea_agent` as not, but says nothing about
  `klea-eval`, so it needs one sentence stating whether `klea-eval` is
  published.  (The second gap -- the `Packages at a glance` intro sentence
  not matching the table -- is resolved: the table now lists the four in-repo
  packages, since `mcp_pkg`/`neuroml_mcp` moved to its own repository,
  https://github.com/NeuroML/neuroml_mcp.)
- Automatic retry on the `409` awaiting-answer state, **deferred** to a later
  pass in the main git worktree (agent-side change, not eval-harness code;
  nothing is changed in this eval worktree).  The observed seed-0 failure
  mode is a `409 {"detail": "This chat is awaiting your answer."}` response
  that the operator retries by hand with `ctrl+R`; the agent should retry
  automatically instead, because the state is either a transient provider
  error worth a retry or an HITL node pausing for input.
- Autonomous mode (no HITL, no path checking), **deferred** to the same later
  pass in the main git worktree (agent-side change, not eval-harness code).
  The HITL nodes have to be removed and path checking relaxed so a task runs
  to completion without human intervention.  Step-4 finding: every turn is
  posted with `client_context.cwd` pinned to
  `context.run_dir / 'workspace'` (`_build_payload` in
  `eval_pkg/klea_eval/runners/http.py`), so relaxing the permission root has
  to follow that cwd -- the harness keeps pinning the run workspace while the
  agent stops gating paths.
- `klea-eval summary` / `api.suite_summary` cannot know the scheduled case
  set when `case_ids` is not supplied, so a scheduled case that published no
  run cannot be scored there (unlike `scoring.aggregate_suite`, which scores
  it as 0.0).

## Infrastructure / correctness

- Structured-output ladder: `json_schema` is tried first, and a rejected or
  failed call falls back to the plain prompt (schema carried as text).  An
  intermediate `json_object` (JSON mode) step could help endpoints that reject
  `json_schema` but accept `response_format={"type": "json_object"}` (observed
  for `beam-free` on opencode-go).  Keep it per-call, not cached, and bind
  `response_format` directly while reusing the existing tolerant parser, rather
  than `with_structured_output(method="json_mode")` (which rewrites the prompt
  with duplicate schema instructions and still enforces nothing server-side).
  Deferred 2026-10-28: the opencode-go transient 400 that prompted this is
  handled by treating HTTP 400 as a per-call structured failure.
- Checkpoint store growth: `checkpoints.db` grows with every super-step (each
  checkpoint stores the full state, so a long agent session reached ~480 MB
  for ~880 checkpoints).  Investigate compaction / retention: does LangGraph
  offer a more efficient mechanism (e.g. `DeltaChannel` delta storage, a
  per-thread checkpoint retention/pruning policy, or `checkpoint_during`),
  and is the full per-super-step history needed for resume?  A pragmatic
  fallback is a retention policy (keep the last N checkpoints per thread);
  confirm it does not break resume (ADR-0043) or HITL
  (`interrupt`/`Command(resume=...)`, ADR-0046).  Measure first (per-checkpoint
  size, super-step count) before choosing.  On-disk space reclamation is now
  handled by the threshold-gated `VACUUM` run after deletes (ADR-0023); row
  retention/compaction remains open.

- Path-containment limits (`check_path_access`, mcp-permissions): containment
  is path-based and taken as a snapshot.  A hard link inside the root to an
  inode whose other names are outside it is allowed (undetectable path-wise);
  a path swapped for an external symlink between the check and the open
  (TOCTOU) could still be opened; and a file that grows between the `max_bytes`
  stat and the read can exceed that cap.  Hardening would need a per-open check
  (`openat`/`O_NOFOLLOW`) and a bounded read; documented as known limits in
  `permission.py` and `devdocs/system/file-tools.md`.
- Path-permission follow-ups after interactive approval (ADR-0007 update
  2026-10-08): the client-side gate is now the single enforcement point and it
  is advisory.  (a) Standalone `klea-mcp` / `nml-mcp` used by non-Klea clients
  have no path gate; there is no MCP standard that enforces path access
  (`roots`/`elicitation` are server-cooperative), so standalone containment
  would need a server-side middleware reusing the detector.  (b) "allow for
  session" is thread-scoped in `BaseGraphSchema.allowed_dirs`; `/paths` can
  list, add and remove those entries, but a cross-thread/global allowlist is
  not implemented.  (c) Visibility filtering
  that hides denied tools from the prompt (opencode `always` model) is still
  deferred.
- Sensitive-file prompting (ADR-0007 update 2026-10-08) is implemented as the
  client-side second round (`klea_utils/mcp/sensitive.py`,
  `BaseGraphSchema.allowed_files`).  Considered but not implemented: redacting
  secret-looking content from tool *results* before they reach the model
  (reuse `plogging.mask_sensitive` patterns).  Two concerns: it means
  inspecting every tool output, and a user who approved a sensitive file has
  arguably accepted that the model sees it.  Low priority unless a concrete
  exfiltration case appears.
- Token-usage tracking / benchmarking: still open on the backend: only the
  first retried step of a batch carries the evaluator retry detail
  (`agent_pkg/klea_agent/nodes/operational_evaluator.py:535-542`), so a batch
  that retried several steps under-reports `evaluator_retry_total`; a stable
  node key for per-node aggregation is also still needed.
- Prompt-cache A/B on volatile system-prompt content (deferred, unmeasured):
  `_get_system_prompt` (`utils_pkg/klea_utils/nodes/base.py:1228-1253`) keeps
  `context_summary` and the `Model in use:` line inside the one
  `ephemeral`-tagged block (`base.py:468-501`, `anthropic`-only gate), and
  Anthropic matches that block as a unit, so either changing busts the whole
  ~2-3k prefix (ADR-0028).  Variant A = current assembly; variant B = same,
  with `context_summary` and the `Model in use:` line moved into a trailing
  message after the breakpoint.  Metric: per-call `input_tokens`/
  `output_tokens`/`cached_tokens` already logged at
  `nodes/abstract.py:545-561` (DEBUG per call, INFO on hit); `cached_tokens`
  is cache-read only and writes fold into `input_tokens`
  (`graph/schemas.py:31-33`); do not attribute from the aggregated
  `token_usage_ledger` (`graph/reducers.py:add_usage_ledger`).  Matrix:
  Anthropic Sonnet + Haiku
  tier, `openai:gpt-4o`, native `deepseek:`, a Gemini route and
  `ollama:qwen3:0.6b` as a zero-hit control; turn shapes short 2-node, long
  5+ node with tools, compaction, TTL replay; 5 runs per cell over 5 threads,
  repeated in a second session, median/IQR.  Act only if B cuts
  cost-equivalents >=5% on the long/compaction cases for Anthropic,
  reproduced in >=4/5 runs and the second session, with short turns within
  2%, no cell worse, and the remaining block still above that model's
  minimum cacheable length; reject if the delta is inside run spread (<2%),
  the gain is Anthropic-only with <=0 net, the block drops below a model
  floor, or short turns regress >2%.  Expected default outcome: rejection.
  Gate: no prompt contract, `_get_system_prompt` assembly or graph-wiring
  change before this is run and the threshold met.  Revisit when the
  `eval_pkg` benchmarking suite lands.
- Time-to-first-token (TTFT) logging for all LLM invocations (observability
  improvement): record per-call first-token latency so slow starts are visible.
  Currently blocked because streaming is deliberately disabled:
  `LLMModel.build_config()` sets `overrides["disable_streaming"] = True`
  (HuggingFace: `streaming = False`) to avoid `astream_events` inflating
  `usage_metadata` (langchain#30429), so `on_llm_new_token` /
  `on_chat_model_stream` never fire for node invocations.  Revisit once the
  LangChain fix lands.  Planned change points: an `AsyncCallbackHandler` (not
  `BaseCallbackHandler`) keyed by `run_id`, with the per-run start in
  `on_chat_model_start`, the first-token latency in `on_llm_new_token` /
  `on_chat_model_stream`, and cleanup in `on_llm_end` / `on_llm_error`, in a new
  `utils_pkg/klea_utils/callbacks.py`; attach it once via the `callbacks` key of
  the `RunnableConfig` returned by `LLMModel.build_config()`
  (`utils_pkg/klea_utils/llm.py`, ~line 2048) so all four
  `BaseLLMNode._invoke_llm` call sites in `utils_pkg/klea_utils/nodes/base.py`
  are covered.  Caveats: multiple LLM calls per node (validation-retry loop in
  `nodes/abstract.py:437-485`, `_invoke_with_retries`, structured->plain
  fallback); the synchronous structured-output capability probe at `llm.py`
  ~1274 bypasses `build_config`; update `devdocs/system/streams.md` in the same
  change.

- Sphinx build: importing `mcp` / `fastmcp` fails only inside the Sphinx
  process (not reproduced in isolation; 2026-10-02 session).  Unresolved;
  revisit if the MCP autodoc paths must build.

## Configuration / UX

- Optional `KLEA_AGENT_ACCESS_LEVEL` env default (deferred; JSON config
  default used instead).
- Third-party trust roadmap (consent loop, sandbox-by-default, curated server
  registry), deferred per ADR-0037.
- Credentials follow-ups (ADR-0042): per-request/session-only keys that are
  never persisted server-side (web/TUI parity); OS keyring support (desktop
  only, absent on headless servers); `{env:VAR}` references in place of stored
  secrets; and encryption at rest with a key from the deployment's auth
  provider (Keycloak) once deployments authenticate.
- Per-run safety toggles for an attached server: the `klea headless` flags
  (`--path-check`, `--path-check-stance`, `--hitl/--no-hitl`, `--unattended`)
  only configure a server the command spawns itself.  True per-run toggles for
  an already-running or remote server need new fields on `ChatPayload`
  (`agent_pkg/klea_agent/api/chat.py`) plumbed through the streaming path.
- Model variants (design/ADR first): `ParsedModelName.variant` is parsed and
  round-tripped (`provider:model#variant`, commit 73f48b17) but nothing reads
  it as a request yet.  The de-facto standard is opencode's
  `provider/model#variant`, a named request
  overlay deep-merged into provider/model settings.  opencode sources variant
  names from models.dev `reasoning_options` (Klea's catalog already carries
  this field; the client just does not read it yet), plus hardcoded heuristics
  and config `variants` overrides, and maps each variant to provider-specific
  request kwargs.  Klea would need: `reasoning_options` access in
  `klea_utils/models_catalog.py`; provider -> LangChain kwargs mapping (e.g.
  ChatOpenAI `reasoning_effort`/`reasoning`, ChatAnthropic
  `thinking`/`reasoning_effort`); a config `variants` section; `#variant`
  parsing in `parse_model_name` (`provider:model#variant[:suffix]`); picker
  support (dropdown from `reasoning_options`, free-text fallback); and an ADR.
  Adopting provider thinking/model variants presupposes the native
  tool-calling loop, so reasoning-content continuation (echoing
  `reasoning_content` / preserving thinking blocks across tool-call turns)
  must be revisited at that point; see the update clause in ADR-0034.  The
  first prerequisite (`reasoning_options` access) is tracked in its own entry
  below.
- Per-model parameter capabilities (backend -> API -> UI): send only the
  parameters a model actually supports and derive reasoning effort from the
  catalogue.  models.dev already carries `temperature`, `reasoning`,
  `reasoning_options`, `structured_output`, `tool_call`, `attachment` and
  `interleaved` per model; the client ignores them, so a node temperature or
  an unsupported `reasoning_effort` is sent to models that reject it.
  Backend phase: a frozen `ModelCapabilities` accessor plus
  `get_catalog_model_capabilities()` beside `get_catalog_model_limits()` in
  `utils_pkg/klea_utils/models_catalog.py` (None for unknown provider/model,
  reading the verbatim cached JSON); a capability-to-wire mapping helper
  beside `apply_provider_overrides()` in `utils_pkg/klea_utils/llm.py`
  (temperature dropped when the flag is false; effort -> `reasoning_effort`
  on chat completions / `reasoning.effort` on responses; budget -> `thinking`
  `{type, budget_tokens}` on messages; toggle -> provider enable/disable
  field); apply it from `build_config()` on the final merged configurable
  dict after the five-layer merge so node-level temperatures (tools picker,
  guard, answer-general, summarise-memory) are filtered too, leaving the
  existing strip stage in `utils_pkg/klea_utils/nodes/base.py` unchanged; and
  a runtime rejection fallback modelled on
  `mark_structured_output_unsupported()` (`llm.py:940-1009`) for parameters
  the catalogue cannot declare.  API phase (done): the provider branch of
  `get_model_catalogue()` (`utils_pkg/klea_utils/api/models.py`) now returns a
  `capabilities` mapping keyed by model id, and the client mirrors it in
  `fetch_catalogue_capabilities()` plus `CatalogueCache.load_capabilities()` /
  `capabilities_for()` (`utils_pkg/klea_utils/ui/model_config.py`); commits
  65e5583d (server) and e33dc561 (client).  UI phase (done): both dialogs read
  the capabilities through `CatalogueCache.load_capabilities()` /
  `capabilities_for()` and shape what they show from them only -- the web
  (`ui/web/nicegui/components/model_dialog.py`) and TUI
  (`ui/tui/components/model_dialog.py`) model dialogs show `capability_note`
  next to a model that rejects temperature, and a reasoning-effort selector fed
  from `reasoning_effort_options()`; the chosen effort persists as the
  `#variant` of `provider:model#variant`, which `parse_model_name` /
  `join_model_string` and `parse_model_origin` / `build_model_string` now
  round-trip; commits 73f48b17 (web) and 72044e77 (TUI).  An uncatalogued,
  unreachable or `ollama`/`huggingface` model leaves both widgets hidden and
  the model string exactly as it was.  Deferred / needs local override: other
  sampling params (`top_p`, `top_k`, penalties, `seed`, `stop`, `logprobs`);
  temperature ranges/defaults (the catalogue flag is boolean only);
  `ollama`/`custom` endpoints absent from the catalogue (left untouched); and
  the full named-variant overlay + ADR from the variants entry above.  Also
  deferred from the API phase: the OpenAI Responses reasoning wire mapping
  (`system/model-parameters.md` section 5); a synchronous
  `fetch_catalogue_capabilities` counterpart; and consuming `structured_output`
  / `tool_call` / `attachment` / `interleaved` in the dialogs (the API exposes
  them but no client reads them yet).  Deferred from this UI phase: teaching
  `apply_model_capabilities()` to read the `#variant` effort back out of the
  parsed model string and map it to the provider wire field, so a saved
  `openai:gpt-4o#high` is actually sent as `reasoning_effort` (today the
  dialogs only persist it, and the gate still reads the explicit
  `reasoning_effort` configurable key); and pre-selecting the saved effort in
  the pickers when a role's model already carries a variant -- the TUI seeds it
  from `ModelOrigin.variant`, but the web picker opens on `(default)` while
  still restoring the stored variant on save through `build_model_string`'s
  `original`.  Note:
  several test modules patch only
  `klea_utils.llm.get_catalog_model_limits` to stay offline, so the gating
  change must not trigger a network fetch when no catalogue entry is found
  (or those modules must also patch the new accessor).
- Verify the HuggingFace local (`:local`) backend end to end once a working
  local `torch` is available; the maintainer's env has a broken CUDA build
  (`undefined symbol: ncclCommResume`).

- Per-session stores config is TUI-only: only the loopback TUI sends a
  per-chat `stores_config` (through `client_context` and tool-call `_meta`).
  The web UI and any remote/non-loopback client still fall back to
  `KLEA_STORES_CONFIG_FILE`, so adopting the same per-chat stores config in
  those frontends remains deferred.
- The FastMCP lifespan stores key is reserved but unimplemented: the
  resolution order keeps its top slot (higher precedence than request
  `_meta`) for server-side wiring, but nothing registers or reads it yet
  (`STORES_CONFIG_SERVICE` stays unregistered).

## Sessions / working directory

- Per-session project root follow-ups (ADR-0053):
  - **Operator allowlist** (needs auth): without authentication the root is the
    user's free choice (they run the server).  An authenticated/multi-tenant
    deployment should bound what a session may choose before `/cwd` is exposed
    to untrusted users.
  - **MCP roots interop**: Klea sends absolute paths and gates client-side;
    servers that rigidly enforce MCP roots or prefix all paths with a root are
    incompatible (ADR-0053).  Advertise roots only if such servers become a
    target.
  - **cwd-dependent / remote servers**: the bundled server now runs with the
    client cwd (ADR-0055), so its cwd-dependent work is covered.  An *external*
    server (whose invocation the client context does not change) or a remote
    server that does not share the client's filesystem remains out of scope;
    only OS sandboxing is a hard boundary (advisory gate, ADR-0007).
- Chat ordering tie-breaker in `SessionStore.list_chats`
  (`utils_pkg/klea_utils/api/sessions_db.py:251`): the query ends in
  `ORDER BY cs.updated_at DESC` with no secondary sort key, so two chats whose
  `updated_at` land in the same clock tick come back in arbitrary (rowid)
  order and `--continue` can resume the wrong chat.  Trigger: a coarse wall
  clock -- on Windows CPython 3.12 `datetime.now()` (via `_now`,
  `sessions_db.py:209`) resolves to 15.6 ms, so back-to-back writes tie;
  Python 3.13 switched that clock to 1 us precision, which is why the same
  sequence does not tie on Linux/macOS.  No existing column can break the
  tie: `created_at` and `rowid` follow *creation* order, so on a tie they put
  the newer-but-unused chat first, which is the wrong answer for
  `--continue`.  Proposed fix: a monotonically bumped sequence column (e.g.
  `touch_seq`) written wherever `updated_at` is written -- `create_chat`
  (INSERT, `sessions_db.py:315-318`), `add_message` (:981-983),
  `add_messages` (:1021-1023), `rename_chat` (:449-451), `touch_chat`
  (:462-464) and the per-chat override helpers (:642-644, :659-661,
  :676-678) -- plus `ORDER BY cs.updated_at DESC, cs.touch_seq DESC`.  That
  is a schema migration plus those call sites.  Deferred: the committed test
  fix
  (`utils_pkg/tests/test_sessions_db.py::test_add_message_bumps_updated_at_so_continue_picks_the_last_used_chat`)
  freezes `SessionStore._now`, so CI is green on all platforms and the
  same-tick tie is a latent ambiguity, not the failure that was observed.

## Frontends / TUI

- Client-context envelope follow-up (ADR-0055): the TUI sends its cwd/env/
  interpreter as one `client_context` request field.  Keep `mode` out of that
  envelope: the checkpointed `Mode`, mutated only by the `/mode` graph command,
  is the single authority, while `client_context` is only the loopback runtime
  carrier for cwd/env/interpreter and is never placed in graph state.  The
  remaining per-run request fields (such as `access_level`) can still be folded
  into the same client-facing shape.  Keep `model_overrides` server-resolved
  and persisted; do not move model selection into the per-query client context.
  Deferred to avoid API churn in the initial isolation work.
- Pre-dispatch `running tools` notice: emit a notice through `_emit_notice`
  before dispatch and group repeated tool names (for example `4x grep`) in
  `tools_caller.py`, leaving the status-pane tool block unchanged.  Deferred,
  not started.

- Status-pane plan persistence: the streamed plan section is cleared at each
  turn start (`state_sections = {}` -- web `stream.py`, TUI `app.py`), so it
  disappears until the Planner re-emits it, and both panes auto-scroll to the
  bottom (`scroll_end`), hiding the plan (the first section).  Keep it visible
  "until changed": (a) clear all sections *except* the shared `plan` key at
  turn start (or do not reset at all, letting nodes overwrite by key), and/or
  (b) render the plan as a pinned element at the top of the status pane,
  outside the scrolling state body.  The review ask no longer depends on the
  status pane for the plan: it carries the synthesized progress digest and all
  pending steps (ADR-0051 update), so this is now a general status-pane UX gap
  rather than a HITL one.
- Follow-theme styling: the TUI uses Textual theme variables throughout (panel
  backgrounds `$surface`/`$panel`, muted text `$text-muted`, the errored
  tool-header `$error`).  Two gaps remain, both deferred.  (a) Some Textual
  themes (for example `solarized-dark`/`solarized-light`) set
  `$surface == $panel`, so the chat/status panel split is invisible; this is an
  upstream theme-design choice, not something Klea can fix without overriding
  the theme's own tokens.  (b) Content rendered through Rich (`Markdown`, and
  `Syntax` for diffs/code) carries Rich's own palette (for example the pygments
  syntax style) rather than the Textual theme, so code blocks do not follow a
  theme change; making them follow needs Textual-native rendering (or a
  re-render on theme change).
- TUI Rich Markdown selection polish: Rich centers H1 headings, so dragging
  from the left edge of an answer selects leading layout spaces before the
  heading text (the text itself selects normally).  Consider left-aligning H1s
  in transcript bodies or trimming leading layout whitespace in copied text.
- Client-side command output (`system` bubbles) is not persisted (the server
  never sees client commands), so it is lost on reload.  Decide whether to
  persist it.
- `chat_events` retention/pruning: the per-chat UI-event store grows with
  every run; add a retention/size policy (cf. the checkpoint-growth item).
  On-disk space reclamation is handled by the threshold-gated `VACUUM` run
  after deletes (ADR-0023); row retention remains open.
- Chat/inspect pagination (later, if needed): the transcript hydrates every
  persisted message of the opened chat and the inspector replays every stored
  event (the web UI loads only the opened chat since issue 248, and both
  frontends cap what is mounted).  Measured for issue 248, one 500-turn chat
  (~16 MB) hydrates in about 0.3 s, so this stays deferred.  If long chats
  become slow, add cursor/keyset pagination
  (for example the last 100 messages / 20 queries plus a load-earlier action)
  at the API/hydration boundary, keeping the complete history in SQLite.
  Web UIs commonly use load-earlier/infinite scroll; the TUI can use a
  load-earlier binding or rely on `/export`.  Deferred until a measured need.
- Cross-frontend sessions / shared identity follow-ups (ADR-0052): (a) a
  remote/multi-user deployment still uses the per-browser NiceGUI session
  cookie, so chats can "disappear" on a new window/browser/profile; a stable
  per-user id requires authentication (the user's username/id) instead of a
  random, browser-bound cookie.  (b) a `klea sessions` subcommand to
  list/delete sessions is a companion nicety.  Caveat: unifying the frontend
  data folders is still not the fix -- `app_name` is both the data dir and the
  log file name, so the server, web and TUI cannot share one `app_name` without
  colliding on `{app_name}.log`.

- Session workspace + attachment commands (`/file`, `/upload`, `/webfetch`;
  P3 of ADR-0047): **deferred -- decide the use cases before implementing.**
  Do not build these until we agree what they are *for*; they otherwise
  duplicate existing tools (`/file` vs `read_file`, `/webfetch` vs
  `web_fetch`/`download_file`).  Strongest candidate: the ChatGPT-style
  "attach a document" flow (the user attaches a PDF -- local, uploaded, or
  fetched -- and the agent analyses it), which also fills a real gap: the
  agent cannot parse a PDF today (`read_file` is binary-blind; Docling lives
  in the batch `StoresBuilder`, not a single-file helper).  Design options:
  (A) Docling-convert the file to Markdown in the session workspace and let
  the agent read it on demand via `read_file`/`grep` -- works now, no prompt
  bloat, token-friendly; (B) chunk/embed into a store and retrieve -- needs
  the retrieval phase, now built for scientific mode as the mode-gated
  `Retrieving evidence` node though the general path still has no retrieval
  capability of its own);
  (C) put the text in the always-rendered `Discovery` context -- simplest but
  bloats every Planner/answer prompt, which is why the "save tokens"
  rationale argues *against* it.  Open questions: pick an option; keep the
  original file alongside the converted text; add a small `Discovery` pointer
  so the agent knows the attachment exists; `/upload` needs the frontend
  `file_picker` capability plus an upload widget; the `[ingest]` extra
  (Docling) becomes a dependency.  Coupled fix: per-chat `DELETE` must clear
  the session workspace (the checkpoint purge is done).

- Full-fledged `/init` (deferred).  The current `/init` hands off to the normal
  agent loop with a canned prompt: non-deterministic, uses the full tool loop,
  and needs full access to write.  A dedicated init node -- bounded exploration
  (fixed reads + one chat call), a path-gated write, and refuse/merge on an
  existing `AGENTS.md` -- can replace it later if the cheap version proves
  insufficient.
- User-configurable conversation-memory settings: the summarisation threshold
  and recent verbatim window are now operator config (`general.memory` in the
  agent config, ADR-0018).  A per-session/user command to tune them (and a
  per-model default) is deferred -- it needs a durable setting plus the
  prompt-assembly window kept aligned.  The RAG's summarise node still
  hardcodes the window; expose the same config for `klea_rag` when needed.

- Slash-command verb/argument-value completion (deferred): the TUI completes
  command names only -- `CommandSuggestions.matches()` bails once the input
  contains a space, and `Command` carries only a free-text `arg_hint` (for
  example `strict|declared|off`), so subcommand verbs and argument values are
  not completed.  Structured argument metadata (typed verb/value lists) is
  needed first.  `devdocs/system/tui.md` records the current out-of-scope
  boundary and must be updated when this is implemented.

- `/run` (P4 of ADR-0047): **deferred -- design under consideration.**  The
  command runs a shell command server-side as a user-invoked action (the
  model does not choose it), but the open question is whether (and how) its
  output should enter the model's context; provenance (a user-run command must
  not look like the model's own tool call) is the crux.  Full notes and the
  chosen "B'" shape: `system/run-command.md`.

- `/skills` (ADR-0047): **implemented** -- the design is
  `adr/0063-skills-loading-and-discovery.md`; the shared primitives (the body
  loader plus discovery) live in `utils_pkg/klea_utils/skills/` (see
  `system/skills.md`), and the agent side is the `/skills` session command
  (`list`/`load`/`unload`/`clear`) and the agent-local `activate_skill`
  tool.  Dual invocation (Planner tool call plus the explicit `/skills`
  command over one shared body loader), the skill format and the
  precedence-ordered discovery paths, the body held as session state in
  `discovery_persistent`, and the permission and access-level gating are all
  in place for the tool-access classification, while trust gating for the
  env, user and system scopes and the pre-dispatch path gate are deferred
  follow-ups (ADR-0063).  `utils_pkg/klea_utils/skills/` is framework-agnostic -- it does
  not import the agent package -- so the same discovery, loading and state
  primitives are reusable by any other klea-utils-based agent.  Tracked in
  https://github.com/NeuroML/klea/issues/51.  The notes below stay open
  (canonical location, package format, UI surface, a non-interactive
  `--skill` preload flag, unvalidated `allowed-tools`, package namespaces).
  - `/skills` lists available skills from their metadata only (the
    `name`/`description` frontmatter of each skill), without loading bodies.
  - The user loads a skill; its body is read on demand at activation rather
    than kept resident for every skill.
  - The loaded body becomes session state inside `Discovery` -- one
    `DiscoveryItem` with `source` = skill name and `content` = skill body,
    next to the `AGENTS.md`/`CLAUDE.md` item -- so `Discovery.render()`
    feeds it to the Planner and the answer-composer and
    `discovery_persistent` keeps it across turns (`InitGraphState`).  Tag
    skill-sourced items as such, so `refresh_project_files` /
    `_drop_instruction_items` keep their drop set limited to
    `PROJECT_INSTRUCTION_FILES` and never evict a skill.
  - Skills are task-scoped, user-level artifacts, not project-specific: the
    user installs them and loads the ones a task needs, and they need not
    live under the project root.  ADR-0063 adds a **project** scope at the
    highest precedence, so a project can ship its own skills that win over
    the user-level and system-level ones; the user-level note still holds
    for the skills a user installs.  Their canonical location(s) are still
    being standardised -- see https://agentskills.io/home and the open
    location proposal,
    https://github.com/agentskills/agentskills/issues/589.  Implement a
    configurable, standard-derived skill search path rather than
    `PROJECT_INSTRUCTION_FILES`-style project-root probing; follow the
    standard as it settles instead of hard-coding a path.
  - `/cwd`: loaded skills are user session state and survive a working-
    directory change.  `/cwd` reconciles only the root instruction item
    (`AGENTS.md`/`CLAUDE.md`); it must not drop loaded skill items.
  - One skill at a time or several at once?  Neither
    https://agentskills.io/home nor
    https://github.com/agentskills/agentskills/issues/589 settles it, but
    several loaded skills, stacked as separate `DiscoveryItems`, is the
    settled shape (`/skills unload <name>` / `/skills clear`).  The
    concurrent-load cap is enforced (`DEFAULT_MAX_LOADED` = 3,
    `agent_pkg/klea_agent/klea_agent.py:229-272`,
    `agent_pkg/klea_agent/skill_tool.py:248-253`) and each body is bounded,
    since resident bodies enter the Planner and answer prompts and
    `Discovery` has no size budget.  Only the possibility that the standard
    changes stays open.
  - Non-interactive `--skill` flag: deferred during the extraction of the
    primitives into `klea_utils.skills`, so a headless or scripted run can
    preload skills without the interactive `/skills` command.
  - Skill UI surface: deferred as noted above -- the terminal and web clients
    have no skills picker yet, so listing, loading and unloading go through
    `/skills` only.
  - Skill package namespaces: deferred with the package-format note, so
    skills can be shipped and named by package without colliding with the
    user-level and system-level ones.
  - `allowed-tools`: the frontmatter field is parsed and validated
    (`utils_pkg/klea_utils/skills/frontmatter.py:159-166`, carried on
    `SkillMetadata.allowed_tools`) but never consumed by dispatch or the tool
    filter -- deferred work.

## Streaming / tool UX

- Token streaming is disabled pending an upstream fix (langchain#30429: the
  graph runs under `astream_events`, which forces chat models to stream, and
  LangChain's streamed `usage_metadata` merge then inflates input/total tokens
  for providers that report usage per chunk).  Klea disables streaming on the
  model instance in `LLMModel.build_config` (`disable_streaming=True`;
  HuggingFace uses its `streaming=False` field, which does not leak into the
  inference params) so usage stays accurate; `token` events are therefore not
  emitted.  (A per-call `stream=False` kwarg does not work: the
  `with_structured_output` `RunnableMap` drops call kwargs.)  Re-enable
  streaming (and the `token` events) when the upstream bug is fixed and a
  live-typing UI lands.

- Durable / resumable SSE stream (architecture).  The graph run currently
  lives inside the HTTP `StreamingResponse` generator
  (`chat_core.stream_response`), so a genuine disconnect (network drop, server
  restart, closed tab) loses the stream; the 15 s `ping` heartbeat only
  prevents idle-timeout/proxy drops during long-running nodes, and retrying
  mid-run can hit the 409 single-flight guard.  Robust long-running tasks need
  the run decoupled from the connection: start the graph as a background task
  keyed by thread, append events to an id-stamped buffer, and make the SSE
  response a subscriber carrying `id:` (`Last-Event-ID`) so a reconnect replays
  from `since` and then continues live.  Also enables attaching to an
  in-progress run from another tab and connection-independent cancel.
  Deferred: sizable change (event buffer + subscription + replay + reconnect
  logic in both frontends).  Buffer/pub-sub backend options: in-process
  (single-worker only; cf. the multi-worker item above), Valkey (the
  open-source Redis fork -- not Redis itself), or a log/broker such as Kafka
  or RabbitMQ.  The heartbeat landed as the interim mitigation.  Other
  terminal agents also decouple the run from the connection and stream events
  over a shared feed (e.g. opencode v2: one global encoded feed with
  per-connection bounded queues); this is context only, not a design to
  adopt.  Klea's buffer/replay contract should be designed independently --
  in particular a global feed does not fit its multi-tenant, unauthenticated
  `user_id` model.
- Exact live per-tool status (to think about - UX, optional).  A coarse
  `running` status is now emitted at the round start and replaced by
  `ok`/`error` at the end (status pane), so a same-resource call that is
  serialised (ADR-0041) or a gated/rejected call reads `running` until the
  round finishes.  Finer per-call start/finish would need optional callbacks
  in `dispatch_tool_calls` (`klea_utils/mcp/dispatch.py`) and emission from
  `gather` child tasks (contextvar / `get_stream_writer` risk; `asyncio.Queue`
  + node-side drainer fallback).  Not a committed item - add only if the
  coarse signal proves insufficient.
- Non-destructive tool calls in the chat (to think about - UX, needs user
  feedback/iteration).  Today read-only context tools (`read_file`,
  `list_files`, `grep`, `find_files`, `web_fetch`) appear only in the status
  and inspect panes; the chat carries artifacts (diffs, command output,
  images) and destructive results only.  opencode shows context tools as a
  collapsed group because its transcript is its activity log; Klea has
  dedicated panes, so this may just be redundant noise.  If pursued, prefer a
  single collapsed summary row ("read 4 files, searched 3 patterns") over one
  row per call, in the status pane or as one chat group.  Not a committed
  item.
- Token streaming has no consumer: nodes marked `stream_tokens = True`
  (e.g. `AnswerGeneral`) emit token deltas, but neither the web nor the TUI
  renders them ("exists for a future live-typing UI").  Wiring a live-typing
  render is deferred (`system/streams.md`).
- Inline media rendering: `image/*` / `audio/*` results fall back to the
  `display` text path; a `display` tool plus media rendering (and
  `image/svg+xml` sanitisation) is deferred (ADR-0040, `system/streams.md`).
- TUI `tool` parity: `tool` stream entries render in the web status/inspect
  panes only; the TUI ignores them (`system/streams.md`).
- Web UI status-pane rebuild cost (deferred): every `usage`/`state`/`context`
  stream event refreshes `status_pane.py`, which recreates the sticky header
  and every section body from scratch even when only one section changed.  Add
  a per-section content signature (the approach of the TUI's
  `status_panel.py::_reconcile_sections`) so unchanged sections stay mounted
  instead of being recreated.  Deferred until the web UI has been profiled;
  see the TODO in `nicegui/components/status_pane.py`.

## Testing

- Fault-injection hook to exercise the resume path end to end: LangGraph has
  no external interrupt/pause API (only `interrupt()` inside a node, or
  LangSmith), so a mid-run node failure is hard to trigger by hand.  Add a
  deterministic test hook (e.g. a debug/fault-injection env var that makes a
  chosen node raise once) so `resume=true` can be tested: the web Retry action,
  checkpoint continuation from the failed node (not the entry node), and
  single-turn persistence (one user row, one assistant row).  (A run *is*
  stopped externally by cancelling its `asyncio.Task` -- see ADR-0043 -- but
  that is cancellation, not the failed-node resume this hook targets.)
- E2E review task must drive the HITL interrupt (ADR-0046/ADR-0051): the
  `review` scenario must pause at a `review` step (`AwaitHuman`), answer
  (approve/revise) or cancel, and assert the resumed run -- including a mid-plan
  checkpoint ("review after the README, before CONTRIBUTING") that exercises
  the review step's position.  Also cover the review workflow added for
  ADR-0051: the `Progress` digest (`ReviewProgress`; skipped for a whole-plan
  approval) and the Evaluator's review-readiness replan
  (`review_readiness=not_ready`).  The CLI-based `agent_pkg/e2e/` harness is
  retained for its scenarios and checks, but needs retargeting to the
  API/SSE (or `eval_pkg`) path because the `cli` subcommand was removed.
- Web UI (NiceGUI) tests: tier 1 (in-process user simulation + fake backend,
  `*/tests/ui/web/`; see `devdocs/system/web-ui-testing.md`) is implemented --
  page render, chat empty-state, hydration, mode/access controls, send flow,
  resumable-error Retry, and the HITL form.  Remaining tier-1 coverage:
  model-dialog rebuild on credential/model change, send<->Stop toggle while
  streaming, and inspector/status-pane refresh detail.  Tier 2 (API/
  orchestrator scenario scripts with multi-turn + HITL and metrics) belongs to
  the `eval_pkg` harness; tier 3 (browser-level `nicegui.testing.Screen` /
  Selenium) is deferred.  The interactive `agent_pkg/e2e/` suite stays a CLI
  smoke runner.
- `rag_pkg/klea_rag/nodes/generate_retrieval_query.py`:
  `_get_default_error_result` returns an all-default `RetrievalQueryOutput()`
  (empty `search_query`); decide whether that should degrade to a clear
  failure/known sentinel.
- FastMCP v4 warning cleanup in the bundled-server tests, **deferred**: the
  annotation-hint test still emits `FastMCPDeprecationWarning` during the
  suite (reported at `utils_pkg/tests/test_bundled_server.py:251` and `:255`,
  where the assertions are already snake_case: `read_only_hint` /
  `destructive_hint` / `open_world_hint`).  The only camelCase remnants in the
  test tree are docstrings -- `readOnlyHint` at `test_bundled_server.py:236-237`,
  `inputSchema` at `utils_pkg/tests/test_graph_base.py:207`, `mimeType` at
  `utils_pkg/tests/test_nodes_tools_caller.py:1101` -- so this is warning-level
  cleanup, not a failing test (the suite's 6 failures are GPU/logger/TUI).

## Frontends / TUI (deferred commands)

- `/inspect` command (deferred): a command that switches the chat panel to the
  inspector view (the transcript/inspector toggle).  It must be added to both
  frontends -- the TUI and the web UI -- as neither exposes it as a command
  today.  (The TUI's :kbd:`Ctrl+I` / :kbd:`Tab` toggle now works: a terminal
  sends Ctrl+I as Tab, which `Screen`'s default `focus_next` binding had been
  swallowing, so the toggle is bound at the screen level instead.)

## Metadata map provenance (deferred)

- Backfill `_provenance` blocks for metadata maps written before the block
  existed, so their fields gain a recorded extraction tier instead of reading
  as `unknown`.
