# Scientific mode: phased work plan

Status: implemented.  Scientific mode is complete and currently being tested,
optimised and evaluated.  This file records the order, scope, dependencies and
exit criteria for the ADR-0065 work
(`devdocs/adr/0065-scientific-evidence-and-claim-verification.md`, cited below as
ADR-0065).

This file is the single tracker for the ADR-0065 work and its implementation
record.  It supersedes the former flat list of ADR-0065 items: no item that
list carried is tracked anywhere else, and phase status is updated here, in
place.  Scientific mode is complete and currently being tested, optimised and
evaluated.  The decisions of record stay in the ADR; this plan records how the
work was sequenced.

Last updated: 2026-12-10.

## Scope

ADR-0065 settled the mechanism (routing-guaranteed evidence decision in
`Retrieving evidence`, per-claim `ClaimVerification` records, a bounded
re-query loop, `Verifying claims` as the sole verdict writer).  This plan
covers the implementation phases behind `devdocs/system/scientific-mode.md`
9.1-9.3.

Docs-only in this file: each phase names the artefacts it produces, but the
phase itself is done when those artefacts exist and their tests pass.

## Already implemented

- `StoreClaimSource` and `ClaimVerification` models in
  `agent_pkg/klea_agent/schemas.py`, with the msgpack allow-list
  registration in `klea_agent.py` (commit `9924dadc`).
- The `claim_verification: dict[int, list[ClaimVerification]]` state key,
  `ResetState` clearing it, and the round-trip and reset tests (commit
  `9924dadc`).
- `VerifyingClaims` in `agent_pkg/klea_agent/nodes/verifying_claims.py`: an
  LLM-backed node whose `_update_state` is the only code that writes the
  key, validating every record with the module-level `claim_record_error`
  helper and failing closed to an explicit `unverified` record.  It is now
  wired into the graph and ships the prompt pair
  `prompts/VerifyingClaims_{system,user}.md`, with a real
  `_get_prompt_variables` supplying its four placeholders (Phase 3;
  ADR-0065).

## The verifier's prompt is a deliverable, not an afterthought

`BaseLLMNode` loads prompts from files, never inline:
`_get_system_prompt` loads `{prompt_prefix}_system` and `_get_human_prompt`
loads `{prompt_prefix}_user` (`utils_pkg/klea_utils/nodes/base.py:1228` and
`:1276`), both through `_load_prompt_file` (`:1281-1290`) and `load_prompt`,
which resolves `<prompt_registry_location>/<name>.md`
(`utils_pkg/klea_utils/llm.py:2437-2446`).  `prompt_prefix` defaults to the
class name (`base.py:313`) and `prompt_registry_location` to a sibling
`prompts/` directory next to the node file (`base.py:330-333`).  The two
required files are therefore:

- `agent_pkg/klea_agent/nodes/prompts/VerifyingClaims_system.md`
- `agent_pkg/klea_agent/nodes/prompts/VerifyingClaims_user.md`

Both are mandatory, not optional: `devdocs/system/prompt-conventions.md`
Rule 1 (lines 39-47) requires a user prompt because a system-only request is
rejected by the Anthropic Messages API, and `_create_prompt_template` raises
`PromptTemplateError` when both sides are empty (`base.py:1345-1348`).  The
system prompt is also the only legal home for the record semantics:
`ClaimVerificationSchema` is description-free under Rule 6
(`prompt-conventions.md` lines 118-139), so the per-origin rules cannot live
in the schema.  Wiring the node without these files would break the prompt
convention rather than merely omit a file.

## Phases

### Phase 0 - Documentation hygiene

**Status.** Done.  Commit `60e9f4a3` ratified ADR-0036 by amendment: status
`accepted`, plus an `Amendment 2026-12-07` section that also rewrote the
ADR-0030 note and removed the `stated but not enforced` wording.  The same
closure is recorded in ADR-0065 itself, so its alternatives, open-item and
status text no longer list the action as open.

**Follow-up (historical).**  This was not pending Phase 0 work.  The earlier
stale wording in `devdocs/adr/0029-agent-correctness-architecture.md:168`
described the scientific layer as "not designed"; ADR-0065 records the
implemented mechanism, and scientific mode is complete and currently being
tested, optimised and evaluated.

**Scope.** Ratify or rewrite ADR-0036 so it no longer describes the
correctness layer as unenforced, and resolve the `stated but not enforced`
note at `devdocs/adr/0030` lines 127-128.

**Dependency.** none.

**Exit criteria.** No devdoc states that grounding, evidence, provenance or
verification are unenforced in a way that contradicts ADR-0065; a
repository-wide search for `stated but not enforced` returns no hit inside
`devdocs/adr/0030`.

**Artefacts.** ADR and devdoc text only.  No source, test or prompt change.

### Phase 1 - Mode monotonicity gate

**Status.** Done.  `Mode.general_locked` records that a session has gone
general (a fresh session and an already-admitted general session both show
`resolved == "general"`, so `resolved` alone cannot discriminate them);
`mode_router.MODE_UPGRADE_REFUSED` (`mode_upgrade_refused`) with its fixed
`MODE_UPGRADE_REFUSED_MESSAGE` is the stable refusal code and message;
`/mode scientific` on a locked session writes no `mode` and reports the
code in its inspect details, while `/mode general` downgrades, records its
reason on `Mode.note` and writes nothing else, so `claim_verification` and
earlier scientific labels are untouched.  `ModeDecision` applies the same
guard at task entry.  Covered by `agent_pkg/tests/test_mode_switch.py`; the
mode and command suites pass (134 tests).

**Scope.** Implement mode monotonicity: the gate fires at admission of the
first user task query while the session is in general mode, a later upgrade
to scientific is refused with the stable error code `mode_upgrade_refused`
and a fixed message, and no `Mode` write happens on refusal.  Downgrade from
scientific to general stays explicit, is recorded on `Mode` with a reason
and retains earlier verdicts and labels (ADR-0065 lines 138-147).

**Dependency.** none.

**Exit criteria.** A test drives a general-mode session task query followed
by a scientific upgrade and asserts the stable code and fixed message with
no `Mode` write; a second test asserts that an explicit downgrade records a
reason and keeps the earlier verdicts and scientific labels.

**Artefacts.** `agent_pkg/klea_agent/nodes/mode_router.py` (`decide_mode` /
`ModeDecision`, `mode_upgrade_refused`, the refusal code and message),
`agent_pkg/klea_agent/commands.py` (`/mode`), `agent_pkg/klea_agent/schemas.py`
(`Mode.general_locked`, the session-level discriminator this phase needed),
`agent_pkg/tests/test_mode_switch.py`, and the existing mode and command
tests.

### Phase 2 - `Retrieving evidence` node and retriever wiring

**Status.** Done.  The delivery spans `agent_pkg/klea_agent/config.py` (a new
`domains` section plus `PerDomainConfig`, which replaces the deferred retriever
wiring with a `RetrieverConfig` built from it, so `source_available` reflects
the configured stores rather than staying `False`, per ADR-0066), the
embedding role in `_setup_models`, the `_configure_resources` retriever
wiring with a real `source_available`,
`agent_pkg/klea_agent/nodes/retrieving_evidence.py` with its prompt pair,
`agent_pkg/tests/test_retrieving_evidence.py`, the domains parsing cases in
`tests/test_config.py`, and ADR-0066.  The node makes a single constrained
decision call whose catalogue domain is confined by a str-backed enum, and a
deterministic RRF-fused lookup reusing the `search_stores` pattern.  It
writes one merged `step_evidence` record per step (its `required`, `domain`
and `attempts` fields plus the nested per-attempt list) only, never a
verdict, and a failed lookup is counted as a failure with the cap of 2
re-retrievals per step enforced rather than treated as a pass.  The node stays
deliberately unregistered until Phase 3, so no run reaches it yet.
Verification: 65 tests passed, `ruff` clean, `ty` clean for the touched files
(the remaining diagnostics are pre-existing in untouched files), and only
Phase 2 files dirty in the worktree.

**Scope.** Unblock the deferred `source_available` / `retriever_config`
wiring in `agent_pkg/klea_agent/klea_agent.py` (lines 824-830), then build
the `Retrieving evidence` node: for each executable step it is routed, it
decides in one place whether evidence is required, which catalogue domain
the lookup is confined to, and the query itself.  It writes evidence, the
chosen domain and the query only, never a verdict, and applies the bounded
re-query loop capped at 2 re-retrievals per step (ADR-0065 lines 86-91,
102-104, 110-111).

**Dependency.** Phase 1: the route is only traversed once the mode resolves
to scientific.

**Exit criteria.** The node and its unit tests exist; a search finds no
verdict write in the node, and no writer of `claim_verification` other than
`VerifyingClaims._update_state`; a failed lookup is recorded as an evidence
failure with the re-retrieval count advanced, not as a pass.

**Artefacts.** `agent_pkg/klea_agent/nodes/retrieving_evidence.py` (plus its
prompt files under `agent_pkg/klea_agent/nodes/prompts/` if the node is
LLM-backed), the retriever wiring change in `klea_agent.py`, and tests.

### Phase 3 - Verifier prompt and graph wiring of `Verifying claims`

**Scope.** Author the two prompt files named above, replace the placeholder
`_get_prompt_variables` override with real variables (the routed step's
claims, the step's own retrieval hits and quotes, the step's retrieval
domain; conditional blocks composed with `_optional_section` per
`prompt-conventions.md` lines 66-83; `validation_feedback` is injected by
the base at `utils_pkg/klea_utils/nodes/abstract.py:466`), and register the
node plus the mode-gated routers in the order `Planning` ->
`Retrieving evidence` -> execution entry -> `Verifying claims` ->
`Evaluating` (ADR-0065 lines 79-84).

**Dependency.** Phase 2, because the retrieval hits and the step's
retrieval domain are the verifier's inputs.  If the verifier authors
citations, the answer-payload citation shape recorded under the second design
track below was a second dependency.

**Exit criteria.** The ADR-0065 confirmation at lines 176-182 holds: the
compiled scientific graph contains exactly one `Retrieving evidence` node
and one `Verifying claims` node, and a mode-keyed traversal test visits both
in the order above; general-mode traversal visits neither.  The existing
assertion in `agent_pkg/tests/test_general_path_graph.py` (lines 144-154)
that no `verif*` / `retriev*` node is registered is updated rather than
deleted.  A prompt-rendering test asserts the conditional blocks are absent
when empty and present when populated (`prompt-conventions.md` checklist,
lines 187-195).

**Artefacts.** `agent_pkg/klea_agent/nodes/prompts/VerifyingClaims_system.md`,
`agent_pkg/klea_agent/nodes/prompts/VerifyingClaims_user.md`, the
`_get_prompt_variables` implementation in
`agent_pkg/klea_agent/nodes/verifying_claims.py`, the node and router
registration in `agent_pkg/klea_agent/klea_agent.py`, and tests.

**Status.** Done (2026-12-08).  Both prompt files ship under
`agent_pkg/klea_agent/nodes/prompts/`, and `_get_prompt_variables` supplies
its four placeholders (`step_block`, `evidence_block`, `step_output_block`,
`domain_line`), with the two optional blocks composed through
`_optional_section` so an absent block renders empty.  `Retrieving evidence`
and `Verifying claims` are each registered once in
`agent_pkg/klea_agent/klea_agent.py`, reached only through the scientific-mode
gates on the planner, review and evaluation edges (`Planning` -> `Retrieving
evidence` -> execution entry -> `Verifying claims` -> `Evaluating`), while
general mode keeps the pre-ADR-0065 transitions.  `tests/test_scientific_graph_wiring.py`
covers the one-per-node registration, the mode-keyed traversal and the
untouched general path; the general-path and verifier prompt-rendering
assertions are updated in place (`tests/test_general_path_graph.py`,
`tests/test_verifying_claims.py`).  Verification: the targeted suite passes
62/62, the general-path suite 12/12, and the touched files are clean under
`ruff check`, `ruff format --check` and `ty check` (the remaining 43 `ty`
diagnostics all sit in pre-existing, untouched files).

**Follow-up.** The verifier resolves the first `pending` plan step from the
plan frontier, so a homogeneous batch that dispatches several steps in one
round is verified only for that single step.  Batching the verifier over the
whole round (a per-step claim map, mirroring the deferred `Reasoning`
batching under ADR-0041) is now scheduled as Phase 6.

### Phase 4 - Deterministic cannot-ground ask and assurance

**Status.** Done (2026-12-08).  The ask is raised in code by both nodes named
below: `VerifyingClaims._cannot_ground_ask` blocks a step whose claims stay
`unverified` once its `step_evidence` record's `attempts` has spent the
`MAX_RETRIEVALS` cap, and
`RetrievingEvidence._record_failure` raises the same ask for the
no-candidate/lookup-error case at the cap (through the module-level
`_blocked_plan_update`).  Each writes the blocked step's question
(`CANNOT_GROUND_QUESTION`, which carries the three existing options) and
`plan.status = "needs_input"`; below the cap the counted failure stands alone.
`agent_pkg/klea_agent/klea_agent.py` gains `_plan_needs_input` and a
`needs_input` outcome on the evaluation router, so the blocked plan reaches
`Awaiting input` instead of the answer.  The ask fires once because a blocked
step is no longer `pending` and both nodes resolve only the first `pending`
step.  `EvaluationSchema` is unchanged: no groundedness, coverage or
confidence field.  Verification: 66 targeted tests pass, `ruff` clean, `ty`
clean for every touched file (the 43 remaining diagnostics are pre-existing in
untouched files).

**Follow-up (historical).**  This was not pending Phase 4 work.  At that point
nothing wrote `verified`, so `Mode.assurance` stayed `unverified`; the
two-valued aggregate's `verified` half was then implemented as Phase 5.

**Scope.** Raise the cannot-ground ask in code, not by the model: a blocked
`needs_input` step plus `plan.status = "needs_input"`, firing once after the
2-re-retrieval cap is spent and offering the existing three options (supply
a source, explicitly switch to general, cancel).  Soft `unverified` claims
proceed with no ask.  Assurance stays two-valued: `verified` only when every
claim of every evidence-requiring step verifies, otherwise `unverified`
(ADR-0065 lines 114-115, 149-155).

**Dependency.** Phase 3: the ask and the assurance aggregate are produced by
the verifier path.

**Exit criteria.** A cap-spent step ends `unverified` with a
`ClaimVerification` record present, never with a missing record (ADR-0065
lines 185-186); the ask fires exactly once; a soft `unverified` claim
reaches the answer with no ask; `EvaluationSchema` still has no
groundedness, coverage or confidence field.

**Artefacts.** `agent_pkg/klea_agent/nodes/verifying_claims.py`,
`agent_pkg/klea_agent/nodes/retrieving_evidence.py` (the no-candidate and
lookup-error case), and tests.

### Phase 5 - Assurance aggregate: `verified` from the run's records

**Scope.** Compute the two-valued aggregate from the run's recorded per-step
claim and evidence results instead of the hard-coded literal, so
`Mode.assurance` becomes `verified` only for a fully verified
evidence-requiring scientific run and every other path keeps the `unverified`
default.  "Every claim of every evidence-requiring step verifies" is read as
every claim that can verify: only a `store` claim reaches `verified`, while a
`user_supplied` claim is attributed and a `prior_work` claim's verdict is left
to `Evaluating`, so neither blocks the aggregate on its own.  A missing
record, a failed-only evidence step, general mode, and the held, refused and
cancelled terminals all stay `unverified`.

**Dependency.** Phase 4.

**Exit criteria.** Tests cover a fully verified run (`verified`), an
`unverified` run with a blocked or soft `unverified` step, and a run with no
record; the refusal and `/mode` paths still end `unverified`; the literal is
no longer written only at task entry.

**Artefacts.** `agent_pkg/klea_agent/nodes/verifying_claims.py` (the pure
aggregate), `agent_pkg/klea_agent/nodes/answer_user.py` (the write site), and
tests.

**Status.** Done (2026-12-09).  The pure `assurance_from_run` in
`agent_pkg/klea_agent/nodes/verifying_claims.py` derives the two-valued label
from the run's own records, and `AnswerUser.execute`
(`agent_pkg/klea_agent/nodes/answer_user.py`), the last node on every answer
path, writes the derived label onto `mode` only when it differs from the
checkpointed one, preserving `requested`, `resolved`, `note` and
`general_locked`; the held, refused and cancelled terminals never reach it and
keep `unverified`.  It returns `verified` only for a scientific run with a
non-empty record set where every evidence step has a record, no evidence step
is a failed-only lookup, and at least one `store` claim exists with every
`store` claim `verified`; `user_supplied` and `prior_work` records do not
block, per the reading recorded in the scope above.  Verification: 50 targeted
tests pass across `tests/test_assurance_aggregate.py`,
`tests/test_answer_user.py` and `tests/test_verifying_claims.py`; `ruff check`,
`ruff format --check` and the import-sort check are clean; and `ty check`
reports no diagnostic in a touched file (the remaining errors all sit in
pre-existing, untouched files).

### Phase 6 - Batch the verifier over a multi-step round

**Scope.** Verify every step a homogeneous batch dispatches in one round (a
per-step claim map) instead of only the first `pending` step, mirroring the
deferred `Reasoning` batching under ADR-0041, and make the same round-based
move on the retrieval side: one per-round decision call carrying one
`EvidenceStepDecision` per step, then a per-step lookup inside that same label.

**Dependency.** Phase 3, and Phase 4 so the cannot-ground ask can block
several steps.

**Exit criteria.** A two-step round yields records for both steps; the ask
still fires exactly once.

**Artefacts.** `agent_pkg/klea_agent/nodes/verifying_claims.py` and its prompt
pair, `agent_pkg/klea_agent/nodes/retrieving_evidence.py` and its prompt pair,
and tests.

**Status.** Done (2026-12-10).  The verifier half landed in `6f3b4aea` and was
extended in `f45e2826`; the retrieval half, the prompt layout and the schema
hygiene landed in `f45e2826`.  The verifier
(`agent_pkg/klea_agent/nodes/verifying_claims.py`) makes a single call
over `plan.next_batch(MAX_BATCH_STEPS)` and returns one record list per step,
each record carrying its `step_number`, its per-step `expected_domain` and its
verdict; it synthesises an explicit `NO_CLAIM_TEXT`/`NO_CLAIM_REASON` record
for a selected step the model omits and rejects a record for a step it was not
given.  The retrieval side
(`agent_pkg/klea_agent/nodes/retrieving_evidence.py`) makes one decision call
per round (one `EvidenceStepDecision` per step) and then performs the per-step
lookup, writing one merged `step_evidence` record per step (carrying
`required`, `domain`, `attempts` and the nested per-attempt list), capping each
step at `MAX_RETRIEVALS`, and raising one combined cannot-ground
ask for the capped steps of the round; the node docstring is corrected and the
decision schema carries no prose description fields.  Both prompt pairs were
re-laid out static-to-system with the dynamic placeholders last.  Verification:
162 `agent_pkg` tests and 2 schema-hygiene tests pass, `ruff check` and
`ruff format --check` are clean, `ty check` stays at the 46-diagnostic
pre-existing baseline with no diagnostic in a touched file, and the work is
committed as `f45e2826`.

**Follow-up.** Two things need a second look before the frontend phase.  (a) A
round's per-step lookups still run sequentially inside the single node
invocation: `manager.retrieve` is synchronous and `BaseLLMNode.execute` applies
the result through a synchronous `_update_state`.  A round is capped at
`MAX_BATCH_STEPS` (8) local store queries, so this is not a bottleneck, and the
deferred limitation is tracked in the backlog for the parallel-retrieval
follow-up.  (b) Cannot-ground ask after batching, **resolved**.  The combined per-round
ask is kept (decision Q1): one `needs_input` plan update blocks every capped
step of the round.  Reading only the model-returned records was a deliberate
design decision at the time, stated in the node docstring, not a slipped
variable or a bug; the decision has since changed (Q2), so the ask now reads the
round's stored records and a synthesised `NO_CLAIM` record raises it when its
step's `MAX_RETRIEVALS` cap is spent and the step is still `pending`, and an
unclaimed cap-spent step blocks the run instead of passing silently.  Phase 7
still renders a no-record step distinctly from an evidence-gap `unverified`.
ADR-0065 and the two system devdocs already state the ask for any capped step
and never exclude a synthesised record, so no ADR/devdoc edit was needed.

### Phase 7 - Frontend scientific UX

**Scope.** Render the per-claim verdicts, quotes and citations in both the
web UI and the TUI.

**Dependency.** Phase 3: no run writes `claim_verification` before the node
is wired (`devdocs/system/agent-node-contracts.md:122`).

**Exit criteria.** Render tests cover three cases: a verified claim, an
`unverified` claim with its reason, and a step with no record, and none of
them is displayed as a silent success.

**Artefacts.** The web UI and TUI render paths and their tests.

### Phase 8 - `eval_pkg` scientific harness task set

**Scope.** Add the scientific-mode task set named in ADR-0065 row 12,
scored deterministically under ADR-0061.

**Dependency.** Phase 3, and Phase 5 for the assurance assertions.

**Exit criteria.** The scientific cases run end to end and score
deterministically with no judge model, and a run over the general-mode cases
is unchanged.

**Artefacts.** `eval_pkg` case files and harness wiring.

### Phase 9 - Independent `chat`-route inline-answer verifier

**Scope.** Verify inline answers produced on the `chat` route (ADR-0029
phase).

**Dependency.** none technically: it shares the `ClaimVerification` record
model but not the task-path nodes.

**Exit criteria.** A chat answer carries per-claim verdicts without the task
path running, and the task-path traversal tests are unaffected.

**Artefacts.** The verifier path for the `chat` route and its tests.

## Sequence

Phases run in the order above.  A phase starts only when the dependency
named in its own `Dependency` line is done.

## Design tracks (historical)

These design tracks were recorded when the plan was drafted and gate no phase.
Scientific mode is complete and currently being tested, optimised and
evaluated; the tracks are retained as history and in ADR-0065 "More
Information".

- Evidence-to-execution provenance and no-bypass enforcement: confirm that
every claim is bound to an executed step, decide how replayed evidence is
marked so that it can never satisfy the provenance check, and decide
whether anything may block the answer (ADR-0065 lines 86-91, 102-104,
110-111).
- Claim-set authoring and the answer-payload citation shape: decide how
strict citation shape validation must be, and whether the claim set is
closed at answer time or fixed by the task (ADR-0065 lines 79-84).
- Approved-source definition: decide what counts as an approved source
(which registries, which document classes, which revisions), where the
definition lives, and how a source is retired without breaking existing
claims (ADR-0065 lines 114-115, 149-155).
- Mode classification and resolution: decide which signals classify a
request as scientific mode, the resolution order when signals conflict, and
how the resolved mode is recorded and audited (ADR-0065, accepted mode
semantics).
- Scientific HITL approval mapping: decide which approval points exist in
scientific mode, how each maps onto the human-in-the-loop flow, and how an
approval granted outside that mapping is rejected (ADR-0065, accepted
approval semantics).
