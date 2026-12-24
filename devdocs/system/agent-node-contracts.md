# Agent node contracts

## 1. Purpose and contract boundary

This document defines the field-level and transition contracts of the Klea general operational agent graph. It covers:

- registered graph nodes and their exact labels;
- the state channels consumed and written by those nodes;
- decisions and deterministic fallbacks at node and router boundaries;
- conditional-edge route labels and their targets;
- the distinction between graph topology and field ownership;
- source and regression-test traceability; and
- artifacts that must be synchronized when a contract changes.

The document is descriptive of the cited implementation, schemas, tests, and architecture records. It does not guarantee that an LLM follows a prompt, that a tool succeeds, that a graph run reaches a particular branch, or that a user interface renders a particular event. Those are runtime outcomes and are outside this contract.

A route label is not itself a registered node. In particular, conditional-edge routers such as `_planner_router` and `_picker_router` are transition-time functions unless the graph explicitly registers them with `add_node`.

## 2. Scope and source hierarchy

### 2.1 Scope

The contract applies to the general operational path assembled in [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py), including the command, mode, safety, route, planning, tool, reasoning, evaluation, review, human-input, answer, cancellation, and memory nodes. Shared node behavior is described where the agent uses a node from `klea_utils`.

The generated Mermaid file is used only to verify topology. Field ownership and fallback behavior are taken from the node implementations and defining schemas, not inferred from the diagram.

### 2.2 Evidence hierarchy

When two artifacts differ, use evidence in the following order.

| Rank | Evidence | Contract use |
|---:|---|---|
| 1 | Node and router implementations under `agent_pkg` and `utils_pkg` | Authoritative runtime code path, update set, and fallback behavior. |
| 2 | [`schemas.py`](../../agent_pkg/klea_agent/schemas.py) and [`state.py`](../../utils_pkg/klea_utils/graph/state.py) | Authoritative field names, types, defaults, validators, and reducers. |
| 3 | `klea_agent.py` path functions, `path_map` entries, and graph registration calls | Authoritative node labels, route labels, and topology. |
| 4 | Focused unit and graph tests | Regression evidence for routing, state updates, and fallbacks. Tests demonstrate covered behavior, not behavior that the implementation does not provide. |
| 5 | Generated [`klea-agent-lang-graph.mmd`](../../agent_pkg/example-configs/klea-agent-lang-graph.mmd) | Topology artifact used to detect stale diagrams. It is not evidence for field-level claims. |
| 6 | ADRs and `devdocs/system` notes | Design rationale and synchronization requirements. Historical `.agents` notes are not normative evidence. |

A change to implementation without synchronized schemas, tests, diagrams, and documentation leaves the published contract incomplete. Conversely, a diagram must not be edited to imply a state update that the owning node does not perform.

### 2.3 Ownership rules

1. A producer owns writes to a state channel for the duration of its contract.
2. A consumer may read a channel without owning it.
3. A topology edge does not imply that the source node writes every field visible to the target node.
4. A prompt variable does not imply a graph-state field, and a state field does not imply that it is rendered into a prompt.
5. An inspection or progress event is not a graph-state update unless the node returns that field in its state update.
6. A router may emit progress or inspection data but normally does not write graph state. Any callback-side update must be stated explicitly.

`Retrieving evidence` and `Verifying claims` each emit one `inspect` entry per
model call via `_get_inspect()` (wrapped by the inherited
`_post_exec_stream()`).  The payload is built in `_update_state()` from the
update the round is returning and left on the per-run node context: the state
`_get_inspect()` sees is the round's *input* state, so reading its records
there would report the stale copies carried in.  Both nodes list the Planner's
prompt fields first in `details` -- `input_prompt` (via
`prompt_value_to_messages()`) and `unprocessed_output` (via
`extract_llm_output_content()`) -- while the pre-plan coverage branch, which
makes no model call, emits neither.  `Retrieving evidence` then reports
`decisions`, the merged `step_evidence` records the round wrote,
`blocked_steps` (the re-retrieval cap is spent) and `missing_decisions`
(selected steps the model returned no decision for) in `details`;
`Verifying claims` reports, after the prompt fields, `requirement_audit` (the
per-step `step_number`, `evidence_required` and `reason` audit entries), the
final round `claims` (after `claim_record_error()` validation and the
`NO_CLAIM` synthesis), `unverified_steps`, `missing_steps` (selected steps
the model returned no
claim for, excluding verifier-agreed exemptions, whose notice reads
`no evidence required`), `plan_blocked` (the deterministic
cannot-ground `needs_input` ask was raised) and `assurance` (computed from
this round's update).  Each attempt row of
`details["step_evidence"][str(n)]["evidence"]` also carries an `excerpts`
list of `{file_name, headings, excerpt}` items built from that attempt's stored
`hits`, where `excerpt` is the whitespace-collapsed passage text capped at
`EVIDENCE_EXCERPT_MAX_CHARS = 200`.  That cap is applied by the single shared
one-line truncation helper `klea_agent.schemas.truncate_plan_goal` (called with
`reserve_ellipsis=False`, so up to 200 characters are kept and `...` is appended
on top of them; `_evidence_excerpt` is a thin wrapper over it).
Both nodes now put their per-item detail
in `summary` as well as the chat notice: `Retrieving evidence` appends the
excerpts to its count summary as `Step <n>: <file>: <excerpt>` items, and
`Verifying claims` lists its claims as `Step <n> [<status>] <claim>` items
(its notice prints the same `[<status>] <claim>` text, one per line under a
`Step <n>:` header, with the claim capped by the same shared `truncate_plan_goal` helper and
a non-empty reason appended as ` - <reason>`).  Both entries are
inspection-only: they never update
graph state (`_update_state()` owns all state writes).

Node-scoped stream events also carry additive identity and attempt metadata
that no node authors.  `node_id`, `run_id` and `step` are stamped by the graph
runner (`_stream_identity` in `utils_pkg/klea_utils/graph/base.py`), and
`llm_calls` (on `usage`) and the 0-based `retry_count` (on `tool` and the tools
caller's and triage router's `inspect`/`state` payloads; consumers add one for
a 1-based attempt number) ride the payloads.  They are
observability data, not graph-state updates, and are not part of any node's
write contract.  They are harness-only and are never rendered by a frontend;
see `devdocs/system/streams.md` for the not-displayed filtering rule.

The `usage` event additionally carries an additive `llm_usage` list beside the
top-level totals and `llm_calls`: one dict per LLM invocation in the node
execution (`input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`,
`reasoning_tokens`), in call order and with validation retries included.  The
top-level totals and `llm_calls` remain authoritative, so a consumer that
ignores the list sees the event it always saw.  `llm_usage` is live-stream only:
`usage` events are not persisted, so a reloaded chat sees only the checkpointed
cumulative totals, never the per-call list.

## 3. Requiredness notation and field conventions

### 3.1 Requiredness

The requiredness column in node input and output tables uses the following notation.

| Notation | Meaning |
|---|---|
| `R` | Required for the stated branch or contract. A missing or unusable value invokes the documented fallback or prevents normal completion. |
| `C` | Conditional. The field is required only for the named branch, mode, lifecycle, or configuration and is otherwise absent or empty. |
| `O` | Optional. The node can proceed without the field and uses its documented default or absence behavior. |

Requiredness is branch-specific. For example, `message_for_user` is conditional on a terminal-answer branch but required before successful terminal delivery.

### 3.2 Types and semantics

- `str`, `int`, and `bool` denote the corresponding Python value shapes.
- `list` and `dict` describe collection shape; the owning schema remains authoritative for item types.
- Capitalized names such as `Mode`, `RouteSchema`, `Plan`, and `EvaluationResult` identify composite schema types.
- A mapping such as `step_outputs[step_id]` denotes a value scoped to one plan step.
- `None` means that the branch does not write the channel. It does not mean that the channel is cleared unless the implementation explicitly clears it.
- Empty string, empty collection, false, and absent are distinct unless a schema reducer makes them equivalent.
- `write timing` states when the channel changes. `lifetime` states when it may be cleared or replaced.

### 3.3 Exact labels

Labels in backticks are exact graph identifiers. They must match registered node names, conditional-edge labels, and `path_map` keys byte for byte. The empty command route is represented by the empty-string label and is not a registered application node.

## 4. State-channel glossary

The canonical definitions are in [`schemas.py`](../../agent_pkg/klea_agent/schemas.py) and [`state.py`](../../utils_pkg/klea_utils/graph/state.py). This glossary records the channels used by the contracts in this document; composite subfields remain governed by their owning schema.

| Channel | Type | Scope | Primary writer | Principal consumers | Lifetime and clearing | Evidence |
|---|---|---|---|---|---|---|
| `messages` | `list` | Conversation | Initialization and message-producing nodes | Mode, safety, route, planning, reasoning, and answer nodes | Conversation-scoped; individual producers may append. | `schemas.py`; `init_graph.py`; `test_general_path_graph.py` |
| `internal_messages` | `list` | Conversation or run | Initialization and internal-work nodes | Memory summarization and internal reasoning | Preserved or replaced according to the owning node and lifecycle. | `state.py`; `summarise_memory.py` |
| `mode` | `Mode` | Run | Mode decision at task entry, then the answer delivery (`AnswerUser.execute`) for `assurance` | Mode router and informing branch; the response and context projections | Recomputed at task entry.  `assurance` is derived at delivery by `assurance_from_run` from the run's own recorded claim and evidence results: `verified` only for a fully verified evidence-requiring scientific run, and `unverified` for general mode, a run with no record, a failed or recordless evidence step, a non-verified store claim, and the refused, held and cancelled terminals; the checkpointed label is kept when the derived one matches. | `mode_router.py`; `answer_user.py`; `nodes/verifying_claims.py`; `test_mode_router.py`; `test_assurance_aggregate.py` |
| `guard_decision` | `str` | Run | Safety guard | Guard router and declining branch | Replaced by each usable guard result or deterministic fallback. | `guard.py`; `guard_router.py` |
| `route` | `RouteSchema` | Run | Route decision | Router, ResetState, and Planner | Replaced on each route decision (`chat`, `continue`, or `task`; `continue` is the default). | `route_decision.py`; `test_route_decision.py`; ADR-0054 |
| `plan` | `Plan` or plan collection | Run | Planner and evaluator | Planner router, binder, tools, reasoning, evaluator, review, and answer composer | Replaced by planner or evaluator according to their contracts; cleared by `ResetState` on a task/continue boundary; cancelled state is preserved for the cancellation branch. | `planner.py`; `reset_state.py`; `test_planner.py`; ADR-0054 |
| `continuation_evidence` | `ContinuationEvidence` or `None` | Session | Answer composer | Planner (`previous_work`) | Written at a terminal answer; preserved by `continue`, cleared by `task` reset. Bounded summary only. | `schemas.py`; `answer_from_results.py`; `reset_state.py`; ADR-0054 |
| `plan_status` | Planner status | Run | Planner and evaluator | Planner and evaluation routers | Advances among planner and evaluation states; terminal values are replaced only by a new run or explicit lifecycle reset. | `planner.py`; `operational_evaluator.py` |
| `tool_calls` | `list` | Batch or run | Tool-call binder | Tool caller and triage | Rebound for a batch or retried group; cleared or replaced according to the graph state contract. | `tool_call_binder.py`; `tools_picker.py`; `tools_caller.py` |
| `tool_results` | `list` | Batch or run | Tool caller | Triage, evaluator, and answer composer | Replaced by the current dispatch result. | `tools_caller.py`; `test_nodes_tools_caller.py` |
| `step_outputs` | `dict` | Plan step | Binder, tools, reasoning, and evaluator as applicable | Evaluator, review preparation, and answer composer | Entries are scoped to plan steps and replaced when their producer writes the step. | `tool_call_binder.py`; `tools_caller.py`; `reasoning.py` |
| `step_errors` | `dict` | Plan step | Binder and tool caller | Triage, evaluator, and answer composer | Replaced by the current error outcome; cleared when the owning operation produces a usable result. | `tool_call_binder.py`; `tools_caller.py`; `triage_router.py` |
| `tool_retry_counts` / `step_attempt_counts` | `dict` | Plan step or batch | Triage callback | Binder, triage, and evaluator | Counts advance through the callback path and are reset by the applicable run or plan lifecycle. | `triage_router.py`; `test_general_path_graph.py` |
| `evaluation` | `EvaluationResult` or equivalent composite | Run | Operational evaluator | Evaluation router and answer composer | Replaced by the latest consistent evaluation. | `operational_evaluator.py`; `test_operational_evaluator.py` |
| `review_progress` | `str` | Turn or review | Review-progress node | Review and human-review nodes | Written only when pending work exists; absent for a skipped or empty digest. | `review_progress.py`; `test_review_progress.py` |
| `command_route` | `str` | Command turn | Command node | Command-route router | Replaced by each command result; an empty value represents the terminal command route. | `commands.py`; `commands/graph.py`; `test_commands.py` |
| `human_feedback` | `str` | Human interrupt | Awaiting-review node | Review router and planner | Written on review revision; the fixed revision prompt is non-empty when feedback is required. | `await_human.py`; `test_await_human.py` |
| `human_input` | `str` | Human interrupt | Awaiting-input node | Planner | Written when an answer is supplied; remains empty when no answer exists. | `await_human.py`; `test_await_human.py` |
| `claim_verification` | `dict[int, list[ClaimVerification]]` | Plan step | `Verifying claims` (sole writer) | `Evaluating`, the answer composer, and `Retrieving evidence` (consumes and blanks the `requirement_dispute` flag) | Keyed by plan step number; cleared by `ResetState` at a task boundary. Record fields, the evidence-requirement audit and the exemption/dispute rules are in the `Verifying claims` node contract (section 5.23). | `schemas.py`; `nodes/verifying_claims.py`; `reset_state.py`; `test_verifying_claims.py`; ADR-0065 |
| `step_evidence` | `dict[int, StepEvidenceRecord]` | Plan step | `Retrieving evidence` (sole writer) | `Verifying claims` (audit and assurance readers) and answer composition (`AnswerUser`) | Keyed by plan step number; cleared by `ResetState` at a task boundary; `StepEvidenceRecord` and `StepEvidenceHit` are msgpack-registered in `klea_agent.py`. Record fields, the decision call, the bounded retrieved-hit text and the re-retrieval cap are in the `Retrieving evidence` node contract (section 5.22). | `schemas.py`; `nodes/retrieving_evidence.py`; `nodes/verifying_claims.py`; `reset_state.py`; `klea_agent.py`; ADR-0066 |
| `corpus_coverage` | `str` | Run | `Retrieving evidence` pre-plan branch (`RetrievingEvidence.execute` via `build_corpus_coverage`, `agent_pkg/klea_agent/nodes/retrieving_evidence.py`) | Planner prompt coverage section (`Planner._get_prompt_variables`) | Written once per run before planning from the stores catalogue only; fail-closed `CORPUS_COVERAGE_UNKNOWN` when no readable catalogue is configured; cleared by `ResetState` at a task boundary. | `schemas.py`; `nodes/retrieving_evidence.py`; `reset_state.py`; `test_retrieving_evidence.py`; ADR-0065 |
| `user_cancelled` | `bool` | Run or interrupt | Awaiting-review or awaiting-input node | Review and input routers, cancellation node | Set on cancellation and retained through the cancellation route. | `await_human.py`; ADR-0046; ADR-0051 |
| `context_summary` | `str` | Session | Automatic or forced memory summarizer | Later LLM nodes | Replaced only by a usable summary; an unusable summary preserves the prior value. | `summarise_memory.py`; `test_nodes_memory.py` |
| `summarised_till` | `int` | Session | Automatic or forced memory summarizer | User-message summarization | Advances to the summarized user-message cursor only after a usable summary. | `summarise_memory.py` |
| `summarised_internal_till` | `int` | Session | Automatic or forced memory summarizer | Internal-message summarization | Advances to the summarized internal-message cursor only after a usable summary. | `summarise_memory.py` |
| `discovery_persistent` | `Discovery` | Session | `/skills` command and the agent-local `activate_skill` dispatch; instruction files via `refresh_project_files` | Planner skill catalog and other prompt builders | Instruction items are reconciled by `refresh_project_files`; skill-tagged items (`origin="skill"`, `source` = skill name, `content` = bounded body from `load_skill`) survive a refresh until unloaded or cleared. | `klea_utils/skills/state.py` (`remove_skill_items`); `schemas.py`; `discovery.py`; `test_discovery.py`; `system/skills.md` |
| `message_for_user` | `str` | Turn or terminal delivery | Informing, command, declining, answer, response, cancellation, and forced-memory nodes | Terminal delivery | Must be non-empty on terminal delivery; replaced by the relevant terminal producer. | `answer_from_results.py`; `answer_user.py`; `await_human.py` |
| `failure_reason` | `str` | Run | Planner and evaluator | Answer composer and failure router | Written for an unplannable or failed outcome and cleared by the applicable success lifecycle. | `planner.py`; `operational_evaluator.py` |
| `replan_reason` | `str` | Run | Binder, triage, and evaluator | Planner router and answer composer | Present only while replanning is required; replaced by a newer replan reason. | `operational_evaluator.py`; `triage_router.py`; ADR-0035 |

Write timing, validation and failure behaviour for the scientific-mode channels `claim_verification` and `step_evidence` live with their owning nodes in section 5: see `Retrieving evidence` (5.22) and `Verifying claims` (5.23).

## 5. Registered-node contracts

### 5.1 Registered-node inventory

The graph has the following registered application-node labels. Route labels are documented separately in section 7.

| Exact label | Kind | Primary implementation | Contract summary |
|---|---|---|---|
| `Initializing` | Initialization | [`init_graph.py`](../../agent_pkg/klea_agent/nodes/init_graph.py) | Establishes the graph's initial conversation and run context. |
| `Determining mode` | Decision | [`mode_router.py`](../../agent_pkg/klea_agent/nodes/mode_router.py) | Resolves the operating mode and any source requirement note. |
| `Informing about mode` | Terminal answer | [`mode_router.py`](../../agent_pkg/klea_agent/nodes/mode_router.py) | Delivers the explanation for a mode that cannot proceed. |
| `Running command` | Command | [`command.py`](../../utils_pkg/klea_utils/nodes/command.py), [`commands.py`](../../agent_pkg/klea_agent/commands.py) | Parses and dispatches a session command. |
| `Checking safety` | Guard | [`guard.py`](../../utils_pkg/klea_utils/nodes/guard.py) | Produces the safe or unsafe guard decision. |
| `Declining query` | Terminal answer | [`fixed_answer.py`](../../utils_pkg/klea_utils/nodes/fixed_answer.py) | Delivers the deterministic unsafe-query response. |
| `Deciding route` | Decision | [`route_decision.py`](../../agent_pkg/klea_agent/nodes/route_decision.py) | Chooses chat, continue (default), or task intent. |
| `Resetting state` | Task boundary | [`reset_state.py`](../../agent_pkg/klea_agent/nodes/reset_state.py) | Applies the full task reset or continuation reset. |
| `Planning` | Plan producer | [`planner.py`](../../agent_pkg/klea_agent/nodes/planner.py) | Authors and validates a plan or a structured planner status. |
| `Binding tool calls` | Binder | [`tool_call_binder.py`](../../agent_pkg/klea_agent/nodes/tool_call_binder.py), [`tools_picker.py`](../../utils_pkg/klea_utils/nodes/tools_picker.py) | Binds planned steps to disclosed tools. |
| `Running tools` | Tool dispatcher | [`tools_caller.py`](../../utils_pkg/klea_utils/nodes/tools_caller.py), [`agent_tools_caller.py`](../../agent_pkg/klea_agent/nodes/agent_tools_caller.py) | Dispatches bound calls and records results or synthetic errors. Klea Agent runs the `AgentToolsCaller` subclass, which overrides the `key="plan"` status hook to attach the structured plan blocks, whose step items read `Step N/total: summary`, and the leading truncated goal line. |
| `Reasoning` | Work step | [`reasoning.py`](../../agent_pkg/klea_agent/nodes/reasoning.py) | Produces the result for a reasoning plan step. |
| `Evaluating` | Evaluator | [`operational_evaluator.py`](../../agent_pkg/klea_agent/nodes/operational_evaluator.py) | Evaluates work and advances, fails, aborts, or requests replanning. |
| `Preparing review` | Review preparation | [`review_progress.py`](../../agent_pkg/klea_agent/nodes/review_progress.py) | Creates a review digest only when pending work exists. |
| `Composing answer` | Answer producer | [`answer_from_results.py`](../../agent_pkg/klea_agent/nodes/answer_from_results.py) | Synthesizes a non-empty terminal answer from run results. |
| `Preparing response` | Answer delivery | [`answer_user.py`](../../agent_pkg/klea_agent/nodes/answer_user.py) | Delivers the final response, prevents a blank terminal reply, and writes the derived `Mode.assurance` (ADR-0065). |
| `Awaiting review` | Human interrupt | [`await_human.py`](../../agent_pkg/klea_agent/nodes/await_human.py) | Collects review approval, revision feedback, or cancellation. |
| `Awaiting input` | Human interrupt | [`await_human.py`](../../agent_pkg/klea_agent/nodes/await_human.py) | Collects a planner input answer or cancellation. |
| `Cancelled` | Terminal answer | [`fixed_answer.py`](../../utils_pkg/klea_utils/nodes/fixed_answer.py) | Delivers the cancellation response. |
| `Summarizing history` | Automatic memory instance | [`summarise_memory.py`](../../utils_pkg/klea_utils/nodes/summarise_memory.py) | Compacts conversation memory as part of the automatic lifecycle. |
| `Compacting memory` | Forced memory instance | [`summarise_memory.py`](../../utils_pkg/klea_utils/nodes/summarise_memory.py) | Performs command-forced compaction and confirms it to the user. |

### 5.2 `Initializing`

**Purpose.** Establish the request and conversation context before the normal operational path makes a mode, safety, or route decision.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `C` | Supplies the initial request context. | Absent conversation content is handled according to the graph input schema; later nodes must not invent user content. | `init_graph.py`; `schemas.py` |
| `internal_messages` | Internal conversation sequence | `O` | Supplies internal context when the caller has provided it. | Internal context is separate from user-visible content. | `init_graph.py`; `state.py` |
| `context_summary` | `str` | `C` | May supply retained session memory. | A prior summary is preserved unless a later usable summary replaces it. | `summarise_memory.py`; `test_nodes_memory.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `C` | Written at initialization when the node establishes the request conversation. | Must not contain fabricated user messages. | `init_graph.py`; `test_general_path_graph.py` |
| `internal_messages` | Internal conversation sequence | `O` | Initialized only when the run owns an internal trace. | Internal messages are not user-visible by definition. | `init_graph.py`; `state.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| A valid request context is available | Continue to mode determination. | Establishes only the channels owned by initialization. | `init_graph.py` |
| Required request context is absent or unusable | Apply the input or graph-level failure contract rather than inventing a request. | No downstream node may treat missing content as a factual user request. | `schemas.py`; `test_general_path_graph.py` |

### 5.3 `Determining mode`

**Purpose.** Resolve the requested operating mode and determine whether the request can proceed under that mode.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `R` | Supplies the request text used by the mode decision. | Empty or unusable request content cannot be silently converted into a scientific verified request. | `mode_router.py`; `test_mode_router.py` |
| `context_summary` | `str` | `O` | May provide retained context. | It is memory, not new user input. | `summarise_memory.py`; `mode_router.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `mode` | `Mode` | `R` | Written by the mode decision. | The resolved mode and its `note` are consumed by `_mode_router_node`. | `mode_router.py`; `test_mode_router.py` |
| `mode.note` | Nested `str` | `C` | Written within `mode` when the selected mode needs explanation or lacks a required source. | Empty note means proceed; non-empty note means inform. | `mode_router.py`; ADR-0030 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Request can be handled by the selected mode | `proceed` candidate | Writes resolved `Mode` with an empty note. | `mode_router.py`; ADR-0030 |
| A scientific request lacks its required source | Inform rather than silently treat the request as verified | Writes the resolved mode and a non-empty note. | `mode_router.py`; `test_mode_router.py` |
| Mode processing fails | Apply the mode implementation's documented conservative fallback | The result must leave `mode.note` and `mode` in a router-consumable state. | `mode_router.py` |

### 5.4 `Informing about mode`

**Purpose.** Deliver the explanation produced by the mode decision.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `mode` | `Mode` | `R` | Identifies the mode being explained. | The node does not reinterpret the mode. | `mode_router.py` |
| `mode.note` | Nested `str` | `R` | Supplies the explanation text. | The informing route is selected because the note is non-empty. | `mode_router.py`; `klea_agent.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `R` | Written for the terminal informing branch. | Must be non-empty for delivery. | `mode_router.py`; `answer_user.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| `mode.note` is non-empty | Inform the user. | Writes a non-empty `message_for_user`. | `mode_router.py`; `klea_agent.py` |
| Explanation text is unusable | Use the node's deterministic non-empty fallback | Do not emit a blank terminal response. | `mode_router.py`; `test_general_path_graph.py` |

### 5.5 `Running command`

**Purpose.** Recognize a valid session-command query, execute the command framework, and expose the command result route.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `R` | Supplies the candidate command text. | A non-command query does not enter command dispatch. | `command.py`; `commands.py`; `test_commands.py` |
| `command_route` | `str` | `O` | May contain the prior command result for lifecycle context. | The current command result replaces it when the command node writes a result. | `commands/graph.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `command_route` | `str` | `R` | Written with the command result route. | Allowed routes include `init`, `compact`, and the empty-string terminal route; unknown or unavailable commands produce a direct reply instead of an invalid handoff. | `commands/graph.py`; `test_commands.py` |
| `message_for_user` | `str` | `C` | Written when the command itself produces user-visible output. | Direct replies must be non-empty. | `commands/graph.py`; `test_commands.py` |
| `discovery_persistent` | `Discovery` | `C` | Written by the server-side `/skills` command: `list` only reads the collection, while `load`, `unload`, and `clear` mutate it and call no model. | A loaded skill stays a skill-tagged item until unloaded or cleared; instruction items are not touched by the command. | `commands.py`; `klea_utils/skills/state.py`; `schemas.py`; `test_commands.py`; `system/skills.md` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Query has valid command syntax | Run the command node. | Writes the command result and route. | `commands/graph.py` |
| Query is not a command | Continue to mode determination. | Does not create a command result. | `klea_agent.py`; `commands/graph.py` |
| Command is unknown or unavailable | Return a direct reply | Does not emit an invalid command handoff route. | `commands/graph.py`; `test_commands.py` |

### 5.6 `Checking safety`

**Purpose.** Produce the deterministic safety decision for the request.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `R` | Supplies the request text checked by the guard. | The guard does not authorize unsafe content. | `guard.py`; `test_general_path_graph.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `guard_decision` | `str` | `R` | Written with `safe` or `unsafe`. | Consumes no conclusion from the safety model and remains `safe`. | `guard.py`; `guard_router.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Guard returns a usable safe result | `safe` | Writes `guard_decision` as `safe`. | `guard.py` |
| Guard returns a usable unsafe result | `unsafe` | Writes `guard_decision` as `unsafe`. | `guard.py` |
| Safety model produces no usable result | Deterministic safe fallback | `guard_decision` remains or becomes `safe`. | `guard.py`; `test_general_path_graph.py` |

### 5.7 `Declining query`

**Purpose.** Deliver the deterministic response for an unsafe request.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `guard_decision` | `str` | `R` | Establishes the unsafe branch selected by `GuardRouterNode`. | The node does not reclassify the decision. | `guard_router.py`; `fixed_answer.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `R` | Written for the declining branch. | Must be non-empty for terminal delivery. | `fixed_answer.py`; `test_general_path_graph.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|---|
| `guard_decision` is `unsafe` | Decline and deliver the fixed answer. | Writes `message_for_user`. | `guard_router.py`; `fixed_answer.py` |
| Fixed-answer synthesis is blank | Use the deterministic non-empty fallback | The terminal response must not be blank. | `fixed_answer.py`; `test_general_path_graph.py` |

### 5.8 `Deciding route`

**Purpose.** Choose whether the request is answered directly as chat, continues
the ongoing work using prior evidence (the default), or starts an unrelated new
goal/plan.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `R` | Supplies the request and conversational context used by route selection. | Missing content does not justify inventing a route rationale. | `route_decision.py`; `test_route_decision.py` |
| `route` | `RouteSchema` | `O` | May contain the previous route during a run. | The current decision replaces the stale route. | `route_decision.py` |
| Forced-chat input | External branch input | `C` | Requires a direct chat answer even if a stale task route exists. | The forced answer must be non-empty before the chat branch is accepted. | `route_decision.py`; `test_route_decision.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `route` | `RouteSchema` | `R` | Written with the selected `chat`, `continue`, or `task` route. | Absent or invalid route output uses the fail-closed continue route. | `route_decision.py`; `test_route_decision.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Route output is usable | Select `chat`, `continue`, or `task` | Writes `route`. | `route_decision.py` |
| Route output is absent or invalid | Select the fail-closed `continue` route | Writes a continue route rather than entering chat accidentally. | `route_decision.py`; `test_route_decision.py` |
| Forced chat has no non-empty answer | Reject the result and retry according to the route contract | Does not enter the task path accidentally. | `route_decision.py`; `test_route_decision.py` |

### 5.9 `Planning`

**Purpose.** Author, validate, and classify the operational plan.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `route` | `RouteSchema` | `R` for the task branch | Establishes that planning is required. | A chat route does not invoke the task planner. | `planner.py`; `klea_agent.py` |
| `messages` | Conversation sequence | `R` | Supplies the objective and conversation context. | The planner may request input but must not invent a missing answer. | `planner.py`; `test_planner.py` |
| `plan` | `Plan` or plan collection | `C` | Supplies prior or revised plan context when replanning. | Revisions are validated like newly authored plans. | `planner.py`; ADR-0035 |
| `human_feedback` | `str` | `C` | Supplies review revision feedback when present. | Empty feedback does not select a revision. | `await_human.py`; `planner.py` |
| `failure_reason` | `str` | `O` | May provide prior failure context during replanning. | It is evidence for planning, not a substitute for a user answer. | `planner.py`; `operational_evaluator.py` |
| `replan_reason` | `str` | `O` | Explains why planning was re-entered. | A supplied reason always wins; when a re-entry carries none, the node derives a short reason from the retained plan (a failed step blocking pending work, or pending steps whose dependencies are unresolved) and renders that instead. | `operational_evaluator.py`; `planner.py`; `triage_router.py` |
| `skills_block` | Prompt variable | `O` | Built by `Planner._get_skill_catalog(state)` from `discover_skills(project_root=...)` and `render_skill_catalog(...)` inside `_optional_section("Available skills", body)`; carries the discovered skill names and descriptions only. | Rendered into the user prompt (`Planner_user.md` `{skills_block}` after observations) so the system prefix stays cache-stable; the heading and body are omitted together when nothing is discovered. | `planner.py`; `klea_utils/skills/discovery.py`; `klea_utils/skills/rendering.py`; `utils_pkg/tests/test_skills.py`; `system/skills.md` |
| `corpus_coverage` / `corpus_coverage_block` | Prompt variable | `O` | Built by `Planner._get_prompt_variables` as `_optional_section("Corpus coverage", ...)` from the run-scoped `corpus_coverage` field written by the deterministic pre-plan `Retrieving evidence` call; the block carries its own heading, the `CORPUS_COVERAGE_INSTRUCTIONS` text (it presents the run as grounded, names the dedicated `Retrieving evidence` node as grounding the planned steps in the user-curated corpus, states that corpus information is authoritative and takes precedence over external sources, and says truncated or unknown coverage is treated as unknown coverage) and the coverage payload. | Rendered into the user prompt (`Planner_user.md` bare `{corpus_coverage_block}` placeholder after observations) so the system prefix stays cache-stable; the whole block (heading, instructions and payload) is rendered only when `state.corpus_coverage` is non-empty, so non-scientific prompts carry no coverage text. | `planner.py`; `klea_agent/nodes/prompts/Planner_user.md`; `nodes/retrieving_evidence.py`; `test_planner.py`; ADR-0065 |

#### Observations prompt variable

The Planner's `observations` prompt variable is `KleaAgentState.planner_evidence()`.

The flat `KleaAgentState.observations_text()` used by the ReasoningNode and the
`tools` picker delegates to `evidence.render_step_observations`
(`agent_pkg/klea_agent/evidence.py:146`) and renders every selected step in
full: there is no character budget, so the model's actual context window is the
only bound and no payload is replaced by a summary. The caller controls scope;
the Evaluator narrows it to the current batch plus the batch's transitive
`depends_on` closure (below).

The Evaluator's `observations` is narrower than the flat rendering: it carries
only the current batch's steps plus their transitive `depends_on` closure,
rendered by `evidence.render_step_observations` from
`OperationalEvaluator._observations_text`
(`agent_pkg/klea_agent/nodes/operational_evaluator.py:102-118`). It does not see
every recorded observation.
That method is a delegate over `render_plan_evidence`: it passes the plan, the
recorded `step_outputs`, the steps the Evaluator flagged with a `step_incomplete`
verdict, and the latest abandoned `plan_history` revision, and
`render_plan_evidence` applies the relevance selection rule (failed steps, the
`depends_on` closure of every pending step, Evaluator-flagged steps, the last
completed step, and the latest abandoned revision). Selected entries render in
full with `StepOutput.render()`; every other recorded step degrades to
`StepOutput.summary()` plus a step reference. A `review` step is never a payload
source: it names no tools, is not judged by the Evaluator, and produces no
`StepOutput`, so it resolves to an empty render. The full rule is documented in
[`agent-planner-evidence-rendering.md`](agent-planner-evidence-rendering.md).

A plan write replaces `plan`, `tool_retry_counts` and `step_attempt_counts`, but
`step_outputs` is replaced by a dependency-scoped retained subset rather than
emptied: `retained_step_outputs` (`agent_pkg/klea_agent/evidence.py`) keeps the
transitive `depends_on` closure of every pending step, every failed step, every
Evaluator-flagged step and the last completed step, guarded on step number,
`kind`, `suggested_tools` and `status`. Everything else is dropped, and the full
clear remains at the task boundary in
`agent_pkg/klea_agent/nodes/reset_state.py`.

Each planned step carries `summary` (the short user-facing line), `details`
(optional internal execution context for the binder, reasoning node and
evaluator; never shown in the status pane or review), and `success_criteria`
(the observable check). `description` remains accepted as a validation alias
for old checkpointed plans; new plans serialize `summary`.

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `C` | Written when the planner produces a structurally valid plan. | Invalid structure or tool-access violations are not executed. | `planner.py`; `test_planner.py` |
| `plan_status` | Planner status | `R` | Written for every classified planner result. | Values are `chat`, `needs_input`, `unplannable`, or `in_progress`. | `planner.py`; `test_planner.py` |
| `failure_reason` | `str` | `C` | Written when the planner fails closed as `unplannable`. | Must explain the cause for the answer composer. | `planner.py`; `test_planner.py` |
| `replan_reason` | `str` | `C` | Preserved or written when planning is entered because of a prior failure. | Consumed by the planner path. | `operational_evaluator.py`; ADR-0035 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Plan is structurally valid and tool-accessible | `in_progress` | Writes the complete plan and runnable step data. | `planner.py`; `test_planner.py` |
| Planner determines the request needs an answer | `needs_input` | Writes the planner status and the request for input; does not invent the answer. | `planner.py`; `await_human.py` |
| Planner determines no task plan is needed | `chat` | Writes chat planner status and routes to route decision. | `planner.py`; `klea_agent.py` |
| Plan violates structure or tool-access rules | Retry with validation feedback within budget | Invalid plan is not executed. | `planner.py`; `test_planner.py` |
| Planning budget is exhausted or no viable plan exists | `unplannable` | Writes `failure_reason`; no invalid plan is executed. | `planner.py`; ADR-0035 |

### 5.10 `Binding tool calls`

**Purpose.** Bind the planned tool steps in the current batch to the disclosed tool implementations suggested by the plan.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Supplies the frontier step or grouped steps to bind. | Only planned tool steps are eligible. | `tool_call_binder.py`; `test_tool_call_binder.py` |
| Available tool context | Tool descriptions and permitted implementations | `R` | Restricts the binder to tools planned and disclosed for the step. | The binder must not substitute an unplanned tool. | `tools_picker.py`; ADR-0020; ADR-0034 |
| Prior binder feedback | Plan, tool, and retry context | `C` | Supports a retry of the same planned tool group. | A retry does not broaden tool access. | `tools_picker.py`; `test_nodes_tools_picker.py` |
| `tool_retry_counts` | `dict` | `O` | Indicates whether the empty-selection retry budget remains. | Count updates occur in the caller callback, not in the router path function. | `triage_router.py`; `klea_agent.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `tool_calls` | `list` | `C` | Written when at least one planned step is bound. | Calls must correspond to the planned tool group. | `tool_call_binder.py`; `tools_picker.py` |
| `step_outputs` | `dict` | `C` | Written with a synthetic error record for an unbindable step when required by the binder contract. | The synthetic record explains the failure without claiming tool execution. | `tool_call_binder.py`; ADR-0035 update |
| `step_errors` | `dict` | `C` | Written for a deliberate binder failure. | Contains one empty-tool failure with a reason. | `tool_call_binder.py` |
| `replan_reason` | `str` | `C` | Written when binder failure requires Planner re-entry. | Must explain that the suggested tool could not be bound. | `tool_call_binder.py`; ADR-0035 update |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| A usable call exists and another batch step is unbound | `bind_next` | Writes the bound call and leaves the remaining step for the next binding pass. | `tools_picker.py`; `klea_agent.py` |
| All batch steps are bound | `dispatch` | Writes the complete group for tool execution. | `tools_picker.py`; `klea_agent.py` |
| Selection is empty or malformed and retry budget remains | `retry_picker` | Advances the attempt counter; no server call occurs. | `tools_picker.py`; `test_nodes_tools_picker.py` |
| Binder cannot bind a suggested tool | Deliberate failure and Planner escalation | Writes one synthetic error, step output, and replan reason; does not substitute another tool. | `tool_call_binder.py`; ADR-0035 update |
| Retry budget is exhausted | `replan` | Leaves a failure reason for the Planner. | `tools_picker.py`; `klea_agent.py` |

### 5.11 `Running tools`

Klea Agent runs `AgentToolsCaller` (`agent_pkg/klea_agent/nodes/agent_tools_caller.py`), a `ToolsCallerNode` subclass whose only difference is the overridden `_get_running_steps_state` hook: it delegates the guard to the shared hook, forwards the state's goal (`state.goal.goal`) and the batch's dispatched step numbers (the same set handed to `plan.render(current_numbers=...)`), and then attaches `content=plan_content_blocks(plan, goal=goal, current_numbers=...)` to the `key="plan"` status section, so the tools caller's plan section carries the same structured `items` block as the Planner and the Evaluator, whose step items read `Step N/total: summary` (`N` the dispatched step number, `total` the number of plan steps, the same progress text as the plaintext `display`), preceded by the single goal line when the run carries a goal. That line is `GoalSchema.goal_label` (`agent_pkg/klea_agent/schemas.py`), which renders the label and owns the whitespace-collapse and 80-character truncation rule; the `klea_utils` base caller obtains it by duck typing the goal object's `goal_label` attribute without importing `klea_agent`. The plan step labels shown in the path-permission ask come from `PlannerPlanSchema.step_summaries()` (`agent_pkg/klea_agent/schemas.py`): they are display-only, derived from each step's `step_number` and `summary`, and the `klea_utils` caller reaches them through the duck-typed `step_summary_getter` without importing `klea_agent`. Dispatch, the access and path gates, and the running/end-of-round status sections are inherited unchanged; Klea RAG keeps the shared base behaviour (preformatted `display` only).

**Agent-local `activate_skill`.** Klea Agent serves the agent-local `activate_skill` (`agent_pkg/klea_agent/skill_tool.py`) in process inside `KleaAgent._run_tools_with_skills` before MCP dispatch; the discovery, bounded body load, and catalog rendering it relies on live in `utils_pkg/klea_utils/skills/` (see `system/skills.md`): the bundled server runs as a separate stdio subprocess and cannot write agent state, so a call naming an unknown skill produces an `is_error` result, a successful activation writes the loaded skill into `discovery_persistent`, and the remaining calls are forwarded unchanged to `_tools_callers_node.execute`.

**Purpose.** Dispatch the bound calls and record each tool result or synthetic error.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `tool_calls` | `list` | `R` | Supplies the calls to dispatch. | Only bound and access-approved calls may reach the MCP server. | `tools_caller.py`; `mcp-permissions.md` |
| `plan` | `Plan` or plan collection | `O` | Provides step identity for associating results and errors. | Results are associated with the originating planned step. | `tools_caller.py`; `agent_tools_caller.py`; `triage_router.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `tool_results` | `list` | `R` | Written after dispatch of the current group. | A denied or failed call is represented by the contract's error result rather than a fabricated success. | `tools_caller.py`; `test_nodes_tools_caller.py` |
| `step_outputs` | `dict` | `C` | Written for a successful or usable tool result associated with a step. | Step-scoped output is replaced by the current result. | `tools_caller.py`; `operational_evaluator.py` |
| `step_errors` | `dict` | `C` | Written for a denied or failed call. | Denial is detected before dispatch; execution failure is detected after dispatch. | `tools_caller.py`; `mcp-permissions.md` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Call passes the access and path policy | Dispatch to the MCP server. | Writes the tool result and any step-scoped output. | `tools_caller.py`; `mcp-permissions.md` |
| Call is denied by access or path policy | Return a non-halting synthetic error. | The MCP server is not invoked. | `mcp-permissions.md`; ADR-0007; ADR-0037 |
| Tool execution fails | Record the error for normal triage. | Writes the tool result and step error; retry count changes occur in the caller callback. | `tools_caller.py`; `triage_router.py` |

### 5.12 `Reasoning`

**Purpose.** Produce the result for a planned reasoning step.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `R` | Supplies the conversational context used by the reasoning node. | Model output does not replace missing user facts. | `reasoning.py`; `test_reasoning.py` |
| `plan` | `Plan` or plan collection | `R` | Supplies the reasoning step and its objective. | Only a planned reasoning step is executed. | `reasoning.py`; `klea_agent.py` |
| `step_outputs` | `dict` | `O` | Supplies prior tool or work results relevant to the reasoning step. | Missing prior work is handled by the node's documented behavior. | `reasoning.py`; `operational_evaluator.py` |
| `evaluation` | Evaluation result | `O` | May provide evaluator context on a later pass. | It does not bypass evaluator validation. | `operational_evaluator.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `step_outputs` | `dict` | `R` | Written with the reasoning step's result or explicit fallback marker. | The step remains available to evaluator handling. | `reasoning.py`; `test_reasoning.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Reasoning model returns a usable conclusion | Record the conclusion for the step. | Writes the step output. | `reasoning.py` |
| Reasoning model returns no conclusion | Emit the explicit no-conclusion fallback marker. | Does not answer the user from this node; the step remains subject to evaluator handling. | `reasoning.py`; `test_reasoning.py` |

### 5.13 `Evaluating`

**Purpose.** Evaluate completed work and decide whether to finish, continue, fail, abort, or replan.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Supplies plan status, step state, and pending work. | Inconsistent completion cannot silently discard pending steps. | `operational_evaluator.py`; `test_operational_evaluator.py` |
| `tool_results` | `list` | `O` | Supplies dispatch outcomes for evaluation. | Absent tool results are interpreted through the plan and step channels, not fabricated. | `operational_evaluator.py` |
| `step_outputs` | `dict` | `O` | Supplies tool and reasoning outputs. | Outputs are evaluated as step-scoped evidence. | `operational_evaluator.py` |
| `step_errors` | `dict` | `O` | Supplies failures for per-step triage. | Errors remain distinguishable from successful outputs. | `triage_router.py`; `operational_evaluator.py` |
| `step_attempt_counts` | `dict` | `O` | Supplies retry state for per-step failure decisions. | Count updates occur in the caller callback rather than the path function. | `triage_router.py`; `klea_agent.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan_status` | Planner status | `R` | Written after a consistent evaluation. | May reflect completed, aborted, or an intermediate plan state. | `operational_evaluator.py`; `test_operational_evaluator.py` |
| `evaluation` | Evaluation result | `R` | Written with the per-step verdict and optional overall outcome. | Empty or inconsistent evaluation is not accepted silently. | `operational_evaluator.py`; `test_operational_evaluator.py` |
| `step_attempt_counts` | `dict` | `C` | Updated for a per-step failure when the caller callback advances the count. | The evaluator does not claim that a router path function updates counts. | `triage_router.py`; `operational_evaluator.py` |
| `failure_reason` | `str` | `C` | Written when evaluation fails closed or aborts. | Explains the failure to the answer composer. | `operational_evaluator.py` |
| `replan_reason` | `str` | `C` | Written when the evaluator requests a new plan. | A newer reason replaces an older one. | `operational_evaluator.py`; `klea_agent.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Evaluation is usable and all required work is complete | `plan_done` | Writes completed plan status and evaluation. | `operational_evaluator.py` |
| Evaluation is usable and the plan is aborted | `abort` | Writes aborted status and a failure explanation where required. | `operational_evaluator.py`; `klea_agent.py` |
| A replan reason is present | `need_replan` | Preserves the reason for Planner re-entry. | `operational_evaluator.py`; `klea_agent.py` |
| Evaluation is empty or inconsistent | Retry with feedback, then fail closed | No pending work is silently discarded and no inconsistent plan completion is accepted. | `operational_evaluator.py`; control-flow note |

**Step-incomplete retry details.**  A step-incomplete retry emits the
Evaluator's own `inspect` entry with additive retry keys rather than a new event
type: `kind: "evaluator_retry"`, `plan_step` (the step being retried),
`attempt` (1-based, read from `state_updates["step_attempt_counts"]`, which
`_update_state` writes before `_post_exec_stream`) and `max_attempts`
(`self.max_step_attempts`).  The failure reason still rides
`evaluations[step]["reason"]`.  The keys are additive observability data, not a
graph-state update, so the shared reducer and `format_details` render them
without a frontend change.

### 5.14 `Preparing review`

**Purpose.** Create the progress digest presented when a review step pauses the plan.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Identifies the review step and current work context. | A review with no pending work is resolved defensively rather than pausing. | `review_progress.py`; `_next_dispatch`; ADR-0051 |
| `review_progress` | `str` | `O` | May contain the previous digest for comparison. | A skipped or empty digest does not create stale progress. | `review_progress.py`; `test_review_progress.py` |
| `step_outputs` | `dict` | `O` | Supplies completed work since the prior review. | Missing work means there may be no digest to write. | `review_progress.py`; `operational_evaluator.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `review_progress` | `str` | `C` | Written only when work exists since the last review. | A skipped or empty digest leaves no stale progress. | `review_progress.py`; `test_review_progress.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Work exists since the prior review | Generate a digest. | Writes `review_progress`. | `review_progress.py` |
| No pending work exists | Skip the digest and allow defensive plan completion. | Does not create an interrupt or stale progress. | `_next_dispatch`; ADR-0051 |
| Digest generation is empty | Skip or fail according to the review-progress contract. | Does not write an empty replacement. | `review_progress.py`; `test_review_progress.py` |

### 5.15 `Composing answer`

**Purpose.** Synthesize the final user-facing answer from the plan, evaluation, and completed step results. Lead with the user-relevant outcome, explain what was accomplished using the goal, completed steps, observations, and artefacts as evidence, and describe partial completion or remaining work when relevant. Do not narrate tool calls or execution chronology or reproduce tool calls. Summarize results in the answer's own words; do not quote tool-result excerpts by default. Include a brief excerpt only when the user explicitly requests it or it is necessary to explain or substantiate the result.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Supplies the completed or failed plan context. | The composer distinguishes success from failure. | `answer_from_results.py`; `test_answer_from_results.py` |
| `evaluation` | Evaluation result | `O` | Supplies the evaluator's overall and step outcomes. | Absent evaluation is handled by the success or failure fallback. | `operational_evaluator.py` |
| `step_outputs` | `dict` | `O` | Supplies completed work to synthesize. | Missing results must not be fabricated. | `answer_from_results.py` |
| `step_errors` | `dict` | `O` | Supplies failure context. | Failure is described from recorded errors and status. | `answer_from_results.py` |
| `failure_reason` | `str` | `O` | Supplies the planner or evaluator failure explanation. | The composer explains the recorded failure. | `planner.py`; `operational_evaluator.py` |
| `scientific_mode_block` | Prompt variable | `O` | Built by `AnswerFromResults._get_prompt_variables` via `self._optional_section("Scientific mode", ...)`; carries the fixed scientific-mode guidance (present verified claims as verified, unverified or verdictless claims as unverified) only when `mode.resolved == "scientific"`. | The whole block (heading and body) is omitted when the resolved mode is not scientific, so general-mode prompts carry no scientific guidance. | `answer_from_results.py`; `prompts/AnswerFromResults_user.md`; `prompts/AnswerFromResults_system.md`; `test_answer_from_results.py` |
| `corpus_coverage_block` | Prompt variable | `O` | Built via `self._optional_section("Corpus coverage", ...)` from the run-scoped `corpus_coverage` string, when scientific. | Omitted when the resolved mode is not scientific or `corpus_coverage` is empty. | `answer_from_results.py`; `nodes/retrieving_evidence.py`; `test_answer_from_results.py` |
| `step_evidence_block` | Prompt variable | `O` | Built via `self._optional_section("Retrieved evidence", ...)` from `step_evidence` (`dict[int, StepEvidenceRecord]`), rendering per-step required flag, reason, domain, attempts, per-attempt query/file/headings/failed and the bounded retrieved hits (up to 3 per attempt, each with file name, headings and passage text capped at 600 characters including the truncation marker), when scientific. | Omitted when the resolved mode is not scientific or `step_evidence` is empty. | `answer_from_results.py`; `schemas.py`; `nodes/retrieving_evidence.py`; `test_answer_from_results.py` |
| `claim_verification_block` | Prompt variable | `O` | Built via `self._optional_section("Claim verification", ...)` from `claim_verification` (`dict[int, list[ClaimVerification]]`), rendering per-step claims with verdict, origin, source locator, user attribution, cited step, reason and quote, when scientific. | Omitted when the resolved mode is not scientific or `claim_verification` is empty. | `answer_from_results.py`; `schemas.py`; `nodes/verifying_claims.py`; `test_answer_from_results.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `R` | Written for the terminal answer branch. | Must be non-empty; a blank synthesis uses the deterministic success or failure fallback. | `answer_from_results.py`; `test_answer_from_results.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Results support a successful answer | Compose from recorded results. | Writes non-empty `message_for_user`. | `answer_from_results.py` |
| The plan failed or was aborted | Compose the failure explanation. | Writes non-empty `message_for_user` and preserves the recorded failure. | `answer_from_results.py`; `planner.py` |
| Final synthesis is blank | Use the deterministic success or failure fallback | `message_for_user` remains non-empty and no failure artefact is fabricated. | `answer_from_results.py`; `test_answer_from_results.py` |

### 5.16 `Preparing response`

**Purpose.** Deliver the composed terminal response to the user.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `C` | Supplies the composed terminal payload when present. | A blank payload is replaced by the delivery node's fixed non-empty retry message. | `answer_user.py`; `test_general_path_graph.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `R` | Written or preserved as the final delivery payload. | The user never receives a blank final reply. | `answer_user.py`; `test_general_path_graph.py` |

The assistant message appended to `messages` is prefixed with `Final answer for plan
query (<query>): ...` so the plan's final answer survives memory compaction; the
summariser is instructed to preserve it explicitly. `message_for_user`, and hence the
streamed and persisted user-visible reply, remains the bare answer.

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Composed response is non-empty | Deliver it. | Preserves the non-empty terminal payload. | `answer_user.py` |
| Final response is blank | Substitute the delivery node's non-empty retry message | `message_for_user` remains non-empty. | `answer_user.py`; `test_general_path_graph.py` |

### 5.17 `Awaiting review`

**Purpose.** Collect a human decision for a planned review step -- a **same-run approval gate** for the work that runs after it. Presenting a plan for the user to read is a deliverable, not a review. This is a distinct graph instance from `Awaiting input`, although both use `await_human.py`.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Identifies the pending review step and plan state. | A cancelled plan takes the cancellation route. | `await_human.py`; ADR-0051 |
| `review_progress` | `str` | `O` | Supplies the review digest when work exists. | No stale digest is created for an empty review. | `review_progress.py`; `await_human.py` |
| `human_feedback` | `str` | `O` | May contain a prior review response. | Revision requires feedback. | `await_human.py`; `test_await_human.py` |
| `user_cancelled` | `bool` | `O` | May identify an existing cancellation. | Cancellation takes priority over approval or revision. | `await_human.py`; ADR-0046 |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `human_feedback` | `str` | `C` | Written when the reviewer approves or supplies revision feedback. | Revision without feedback receives the fixed non-empty revision prompt. | `await_human.py`; `test_await_human.py` |
| `user_cancelled` | `bool` | `C` | Set when the review is cancelled. | The plan is routed to cancellation and remaining steps do not execute. | `await_human.py`; ADR-0046 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Reviewer approves | Resolve the review step and continue with the next frontier step. | Writes the approval response state. | `await_human.py`; ADR-0051 |
| Reviewer requests revision | Re-enter Planner with feedback. | Writes non-empty `human_feedback` and selects the `planner` route. | `await_human.py`; ADR-0051 |
| Reviewer cancels | Route to cancellation. | Sets `user_cancelled`; remaining steps do not execute. | `await_human.py`; ADR-0046 |
| Revision is requested without feedback | Use the fixed non-empty revision prompt | `human_feedback` remains non-empty and Planner is selected. | `await_human.py`; `test_await_human.py` |

### 5.18 `Awaiting input`

**Purpose.** Collect a planner-requested answer from a human. This is a distinct graph instance from `Awaiting review`, although both use `await_human.py`. The interrupt payload carries `kind` plus `questions`, each entry carrying the blocked step's `step_number`, `summary` and `question`, and no `sections` for a plain needs-input ask; the budget-exhausted guidance ask carries the plan-history `sections`, and review asks carry `kind`, `headline`, `question` and `sections`.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `plan` | `Plan` or plan collection | `R` | Carries the planner's input request and current plan context. | The node does not infer an answer from the plan. | `planner.py`; `await_human.py` |
| `human_input` | `str` | `O` | May contain a prior answer. | A missing answer remains empty rather than being invented. | `await_human.py`; `test_await_human.py` |
| `user_cancelled` | `bool` | `O` | May identify an existing cancellation. | Cancellation takes priority over an answer. | `await_human.py`; ADR-0046 |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `human_input` | `str` | `C` | Written when the human supplies an answer. | Missing answers remain empty. | `await_human.py`; `test_await_human.py` |
| `user_cancelled` | `bool` | `C` | Set when the input request is cancelled. | The plan is routed to cancellation and remaining steps do not execute. | `await_human.py`; ADR-0046 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| An answer is supplied | Re-enter Planner. | Writes `human_input` and selects the `planner` route. | `await_human.py`; ADR-0046 |
| The user cancels | Route to cancellation. | Sets `user_cancelled`. | `await_human.py`; ADR-0046 |
| No answer is supplied | Keep the input unanswered and do not invent facts. | `human_input` remains empty. | `await_human.py`; `test_await_human.py` |

### 5.19 `Cancelled`

**Purpose.** Deliver the deterministic response after a human cancels a review or input request.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `user_cancelled` | `bool` | `R` | Establishes the cancellation branch. | The node does not resume pending work. | `await_human.py`; `fixed_answer.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `message_for_user` | `str` | `R` | Written for terminal cancellation delivery. | Must be non-empty. | `fixed_answer.py`; `test_await_human.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| `user_cancelled` is true | Deliver the cancellation answer and end the run. | Writes `message_for_user`; remaining steps do not execute. | `await_human.py`; `fixed_answer.py` |
| Cancellation text is blank | Use the fixed-answer fallback | The terminal response remains non-empty. | `fixed_answer.py`; `test_general_path_graph.py` |

### 5.20 `Summarizing history`

**Purpose.** Perform automatic conversation-memory compaction as part of the normal memory lifecycle. This node is distinct from the command-forced `Compacting memory` instance even though both use `summarise_memory.py`.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `O` | Supplies the conversation history eligible for summarization. | Existing messages are not erased by an unusable summary. | `summarise_memory.py`; `test_nodes_memory.py` |
| `internal_messages` | Internal conversation sequence | `O` | Supplies internal history eligible for the internal cursor. | Internal and user cursors advance independently. | `summarise_memory.py`; `test_nodes_memory.py` |
| `context_summary` | `str` | `C` | Supplies the prior retained summary. | Preserved when the new summary is blank. | `summarise_memory.py`; `test_nodes_memory.py` |
| `summarised_till` | `int` | `C` | Supplies the prior user-message cursor. | Advanced only after a usable summary. | `summarise_memory.py` |
| `summarised_internal_till` | `int` | `C` | Supplies the prior internal-message cursor. | Advanced only after a usable summary. | `summarise_memory.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `context_summary` | `str` | `C` | Replaced only by a usable new summary. | A blank summary preserves the prior summary. | `summarise_memory.py`; `test_nodes_memory.py` |
| `summarised_till` | `int` | `C` | Advanced to the summarized user-message cursor. | Not advanced for an unusable summary. | `summarise_memory.py` |
| `summarised_internal_till` | `int` | `C` | Advanced to the summarized internal-message cursor. | Not advanced for an unusable summary. | `summarise_memory.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Summary is usable | Replace the retained summary and advance the applicable cursors. | Writes the three summary channels. | `summarise_memory.py` |
| Summary is blank | Preserve the prior summary and both cursors. | No state is erased by the unusable summary. | `summarise_memory.py`; `test_nodes_memory.py` |
| Memory is disabled or unavailable | Do not invoke the summarizer as if it had succeeded. | The automatic lifecycle remains outside the active memory path. | `summarise_memory.py`; `test_commands.py` |

### 5.21 `Compacting memory`

**Purpose.** Perform command-forced memory compaction and deliver a confirmation. This is a distinct graph instance from the automatic `Summarizing history` node even though both use `summarise_memory.py`.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `messages` | Conversation sequence | `O` | Supplies user-visible history eligible for compaction. | Existing history is preserved when the summary is unusable. | `summarise_memory.py`; `test_nodes_memory.py` |
| `internal_messages` | Internal conversation sequence | `O` | Supplies internal history eligible for compaction. | Internal and user cursors remain independent. | `summarise_memory.py` |
| `context_summary` | `str` | `C` | Supplies the prior retained summary. | Preserved for a blank summary. | `summarise_memory.py` |
| `summarised_till` | `int` | `C` | Supplies the prior user-message cursor. | Advanced only after a usable summary. | `summarise_memory.py` |
| `summarised_internal_till` | `int` | `C` | Supplies the prior internal-message cursor. | Advanced only after a usable summary. | `summarise_memory.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `context_summary` | `str` | `C` | Replaced only by a usable forced-compaction summary. | Preserves the prior value for a blank summary. | `summarise_memory.py`; `test_nodes_memory.py` |
| `summarised_till` | `int` | `C` | Advanced to the summarized user-message cursor. | Not advanced for an unusable summary. | `summarise_memory.py` |
| `summarised_internal_till` | `int` | `C` | Advanced to the summarized internal-message cursor. | Not advanced for an unusable summary. | `summarise_memory.py` |
| `message_for_user` | `str` | `R` | Written after successful forced compaction to confirm the operation. | Confirms compaction rather than implying that a blank summary succeeded. | `summarise_memory.py`; `test_commands.py` |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Memory is enabled and forced compaction produces a usable summary | Complete forced compaction and confirm it. | Writes the summary, cursors, and `message_for_user`. | `summarise_memory.py`; `test_commands.py` |
| Summary is blank | Preserve the prior summary and cursors and do not claim successful compaction. | No summary channel is erased. | `summarise_memory.py`; `test_nodes_memory.py` |
| Memory is disabled or unavailable | Do not route to a successful compaction instance. | The command framework returns an unavailable or direct response rather than an invalid handoff. | `commands/graph.py`; `test_commands.py` |

### 5.22 `Retrieving evidence`

**Purpose.** Decide, per routed plan step, whether documentary evidence is required, which catalogue domain and query to use, and perform the bounded lookup that writes `step_evidence` for the round.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| routed plan step(s) (`plan`) | `Plan` round batch | `R` | Resolves from the plan frontier the whole round the Planner hands out via `plan.next_batch(MAX_BATCH_STEPS)`; the round is decided and looked up in one invocation. | An empty selection (`_selected_steps(state)` empty) selects the deterministic pre-plan coverage branch instead. | `nodes/retrieving_evidence.py`; ADR-0065 |
| `RetrieverConfig.domains` | configuration | `R` | Supplies the configured catalogue domains among which the decision chooses each step's domain. | The decision returns the step's domain; the pre-plan coverage build reads the readable catalogue only. | `nodes/retrieving_evidence.py`; `devdocs/system/scientific-mode.md` |
| `step_evidence` | `dict[int, StepEvidenceRecord]` | `C` | Supplies each step's merged record (its `required` flag and attempt counter) as prior context for the round. | A missing record is read as `required` (fail-closed). | `schemas.py`; `nodes/retrieving_evidence.py` |
| `claim_verification` | `dict[int, list[ClaimVerification]]` | `C` | Supplies the verifier's `requirement_dispute` flag for each step of the round. | For each step, records in `claim_verification[step_number]` are folded into one reason: the first non-empty `requirement_dispute` value wins, the rest are ignored. | `schemas.py`; `nodes/retrieving_evidence.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `step_evidence` | `dict[int, StepEvidenceRecord]` | `R` | Sole writer: writes one merged record per step of the round, carrying the `required` decision and its `reason`, the chosen `domain`, the per-attempt `StepEvidence` list (each attempt carrying up to 3 bounded retrieved hits with file name, headings and passage text capped at 600 characters including the truncation marker), the failure marker and the `attempts` count. | A step decided not to need documents keeps an exempt record (`required=False`, no lookup, no attempt) so an exemption reads distinctly from an absent record; `StepEvidenceRecord` and `StepEvidenceHit` are msgpack-registered in `klea_agent.py`; cleared by `ResetState` at a task boundary. | `schemas.py`; `nodes/retrieving_evidence.py`; `nodes/verifying_claims.py`; `reset_state.py`; `klea_agent.py`; ADR-0066 |
| `claim_verification` | `dict[int, list[ClaimVerification]]` | `C` | Blanks the consumed `requirement_dispute` flag on the affected steps' record lists; every verdict, quote, reason and origin is left untouched. | Clear-only write so the guarded edge cannot refire on a stale flag; the node must never write a verdict, assurance or groundedness and, apart from blanking the flag, must never write `claim_verification`. | `nodes/retrieving_evidence.py`; `schemas.py` |
| `corpus_coverage` | `str` | `C` | The pre-plan branch returns the bounded coverage block once per run before planning, built by `build_corpus_coverage(self.retriever_config)` from `render_catalogue` alone. | Fail-closed `CORPUS_COVERAGE_UNKNOWN` when no readable catalogue is configured; bounds `CORPUS_COVERAGE_DOMAIN_MAX_CHARS = 1000` and `CORPUS_COVERAGE_TOTAL_MAX_CHARS = 4000`; cleared by `ResetState` at a task boundary. | `schemas.py`; `nodes/retrieving_evidence.py`; `reset_state.py`; `test_retrieving_evidence.py`; ADR-0065 |
| `plan.status` | planner status | `C` | At the `MAX_RETRIEVALS` cap, the deterministic cannot-ground ask sets it to `needs_input` and writes the capped steps' `needs_input` questions as one combined ask per round. | Only for the no-candidate or lookup-error case at the cap; one invocation blocks every capped step of that round. | `nodes/retrieving_evidence.py`; ADR-0065 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Round has runnable step(s) | One decision call returns one `EvidenceStepDecision` per step (domain, query, short requirement `reason`), then the per-step lookup runs in the same invocation. | Writes one merged `StepEvidenceRecord` per step. | `nodes/retrieving_evidence.py`; ADR-0065 |
| Step's answer is computed, derived or aggregated from the document collections | Prompt counts the step as needing evidence, even when the computation runs in code. | `required=True` unless the decision returns an exemption. | `nodes/retrieving_evidence.py` |
| Decision's query is empty | Falls back to the step summary as the lookup query. | Lookup still runs. | `nodes/retrieving_evidence.py` |
| Step decided not to need documents | Exempt record. | Writes `required=False`, no lookup, no attempt. | `schemas.py`; `nodes/retrieving_evidence.py` |
| Verifier `requirement_dispute` present (first non-empty reason wins) | Forced decided requirement; the dispute's own reason wins over the decision `reason`. | A disputed `required=False` is flipped to `required` and the lookup runs; a disputed `required=True` is flipped to `not_required` and gets the exempt record with no lookup and no attempt; the flag is blanked. | `nodes/retrieving_evidence.py`; `nodes/verifying_claims.py` |
| No candidate or lookup error at the `MAX_RETRIEVALS` cap (re-retrieval capped at 2 attempts per step) | Deterministic cannot-ground ask. | Capped steps' `needs_input` questions; one combined ask blocks every capped step of the round; `plan.status = "needs_input"`. | `nodes/retrieving_evidence.py`; ADR-0065 |
| Lookup succeeds | Deterministic RRF-fused retrieval (reuses the `search_stores` pattern) records per-attempt evidence. | Writes the step's `step_evidence` record. | `nodes/retrieving_evidence.py`; ADR-0066 |
| No runnable batch (scientific pre-plan) | Deterministic pre-plan coverage branch (`RetrievingEvidence.execute`); makes no LLM call and no lookup. | Returns `corpus_coverage` to `Planning`. | `nodes/retrieving_evidence.py`; ADR-0065 |

The node is registered once as `Retrieving evidence` (ADR-0065) and serves two entries: a deterministic pre-plan coverage branch right after `Resetting state` and the scientific-mode gates on the planner, review and evaluation edges, which precede the tool binder or the reasoning node. The pre-plan graph edge is now wired: `_reset_router` routes a scientific run from `Resetting state` to `Retrieving evidence`, and `_evidence_router` returns the pre-plan coverage call (scientific mode, no runnable batch) to `Planning`, while general mode keeps the direct `Resetting state -> Planning` edge; the Planner renders the `corpus_coverage` block as its project-context coverage section. The pre-plan build reads only `render_catalogue` (per-domain description, vector and BM25 store names, filter field names and types; no manifest, `lint_store` or per-document read). A round's per-step lookups run sequentially inside the one invocation (`manager.retrieve` and `BaseLLMNode._update_state` are synchronous), which is bounded by `MAX_BATCH_STEPS` (8) local store queries and tracked as a deferred limitation in the backlog. The tracked topology artifacts (`agent_pkg/example-configs/klea-agent-lang-graph.mmd` and the C4 agent component diagram) were left stale in this change: they already predate the scientific nodes and no test enforces them, so regenerating them is a separate documentation refresh.  Its `inspect` round payload carries, in `details` order, the Planner-format `input_prompt` and `unprocessed_output` first (none on the pre-plan coverage branch, which makes no model call), then `decisions`, `step_evidence`, `blocked_steps` and `missing_decisions`. Each successful attempt also stores up to 3 bounded retrieved hits (`StepEvidenceHit`) carrying file name, headings and normalized passage text capped at 600 characters including a truncation marker, so claim verification can check a claim against the retrieved passage.

### 5.23 `Verifying claims`

**Purpose.** Judge each claim of the round against the retrieved evidence, audit each step's recorded document requirement, and write the per-step `claim_verification` verdicts; it is the sole verdict writer.

#### Inputs

| Field | Kind | Requiredness | Effect and write timing | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| routed plan step(s) (`plan.next_batch(MAX_BATCH_STEPS)`) | `Plan` round batch | `R` | The round the Planner hands out is judged in one LLM call over the whole round instead of one call per step (mirroring the deferred `Reasoning` batching under ADR-0041). | A record whose `step_number` was not in the round is rejected. | `nodes/verifying_claims.py`; ADR-0065 |
| `step_evidence` | `dict[int, StepEvidenceRecord]` | `C` | Supplies each step's merged record (`required` flag, recorded requirement `reason`, `domain`, `attempts` and the bounded passage text of each retrieved hit); the prompt renders that recorded requirement and the retrieved hit passage text in the evidence block so the verifier audits the decision it was given and checks each claim against the retrieved passage text. | A missing record is read as `required`; an explicit `required=False` record can be an agreed exemption. | `schemas.py`; `nodes/verifying_claims.py` |

#### Outputs

| Field | Kind | Requiredness | Write timing and effect | Validation, fallback, and lifetime | Evidence |
|---|---|---|---|---|---|
| `claim_verification` | `dict[int, list[ClaimVerification]]` | `C` | Sole writer: groups the flat structured claim record list into the per-step map; each record carries its `step_number`, the step's `expected_domain`, its verdict, `quote` and `reason`, plus provenance (`origin` in `store`, `user_supplied`, `prior_work` or `tool_output`; `cited_step`; `user_attribution`) and a `StoreClaimSource` locator (`file_name` compulsory, `headings` best-effort). | Required for every non-exempt round; an agreed exemption stores no record for the step. Every other record is validated with `claim_record_error`, failing closed to an explicit `unverified` record; a `tool_output` claim restates what a tool returned and is never verified; a selected step the model omits (with no agreeing audit entry) gets a synthesised explicit `unverified` record (`NO_CLAIM_TEXT`/`NO_CLAIM_REASON`); keyed by plan step number; cleared by `ResetState` at a task boundary. | `schemas.py`; `nodes/verifying_claims.py`; `reset_state.py`; `test_verifying_claims.py`; ADR-0065 |
| `requirement_audit` | structured output list | `R` | Per-step audit entries (`step_number`, `evidence_required`, `reason`) carrying the prompt's third judgement, joined with `step_evidence` before validating any claim. | An entry whose `evidence_required=False` agrees with a step's merged record `required=False` makes an agreed exemption. | `nodes/verifying_claims.py`; ADR-0065 |
| `requirement_dispute` (per record) | `str` | `C` | Written from audit disagreement in both directions when an audit entry's `evidence_required` differs from the step's recorded `required` flag; every stored record for the step carries the audit's own reason (falling back to `AUDIT_DISPUTE_REASON`), and a synthesised `NO_CLAIM` record carries the same flag. | Carries no verdict and is not a duplicate of the record's `reason`; written per record but read per step (first non-empty value wins); a step with no records cannot be flagged; an agreeing audit writes none; `Retrieving evidence` blanks it when consumed. | `nodes/verifying_claims.py`; `nodes/retrieving_evidence.py`; `schemas.py` |
| `plan.status` | planner status | `C` | Each step whose claims stay `unverified` once its `step_evidence` record's `attempts` has spent the `MAX_RETRIEVALS` cap is blocked with its `needs_input` question and `plan.status` becomes `needs_input`. | One invocation raises the ask for every capped step of that round (deterministic cannot-ground ask, ADR-0065). | `nodes/verifying_claims.py`; ADR-0065 |

#### Decision and failure behavior

| Condition | Decision or failure result | State effect | Evidence |
|---|---|---|---|
| Audit agrees with a recorded exemption (`evidence_required=False` and record `required=False`) | Agreed exemption: returned claims are dropped with a warning, `claim_record_error` (including the store-locator and domain check) is not run, no `NO_CLAIM` record is synthesised, any stale record is removed and the step stays absent from `claim_verification`. | Notice reads `Step N: no evidence required`. | `nodes/verifying_claims.py`; ADR-0065 |
| Audit disagrees with the recorded requirement (either direction) | Requirement dispute: every stored record for the step carries the audit's own reason (or `AUDIT_DISPUTE_REASON`), and a step that returned no claim carries it on its synthesised `NO_CLAIM` record. | Stores `requirement_dispute` for `Retrieving evidence` to consume. | `nodes/verifying_claims.py`; `nodes/retrieving_evidence.py` |
| Model returns no claim for a selected step and the audit does not agree it is exempt | Synthesised explicit `unverified` record with `NO_CLAIM_TEXT`/`NO_CLAIM_REASON`. | A `claim_verification` record exists for the step. | `nodes/verifying_claims.py`; ADR-0065 |
| Record fails `claim_record_error` | Fail closed. | Explicit `unverified` record. | `nodes/verifying_claims.py` |
| Record for a step the call was not given | Rejected. | No record stored for that step. | `nodes/verifying_claims.py` |
| Claim with `origin` `tool_output` | Restates what a tool returned; never verified. | Recorded with `origin` `tool_output`. | `schemas.py`; `nodes/verifying_claims.py`; ADR-0065 |
| Claims stay `unverified` at the `MAX_RETRIEVALS` cap | Deterministic cannot-ground ask. | `needs_input` question; `plan.status = "needs_input"`; one ask raised for every capped step of the round. | `nodes/verifying_claims.py`; ADR-0065 |

`Verifying claims` is registered once in the agent graph (ADR-0065), sitting between execution and `Evaluating` so it writes the verdicts before the evaluator judges the step. The guarded `Verifying claims` -> `Retrieving evidence` edge (`_claims_router`) fires only while a disputed step of the round still has a re-retrieval left, that is its merged `step_evidence` record's `attempts` is below `MAX_RETRIEVALS`; otherwise -- at the cap, with no dispute, or when the plan is already `needs_input` because the deterministic cannot-ground ask blocked it -- control falls through to `Evaluating`. `Retrieving evidence` consumes the dispute flag by blanking it on the stored records it read, so the edge cannot refire on a stale flag, and reclassification is bounded by `MAX_RETRIEVALS` and the round's single combined ask. The run-level assurance aggregate (`Mode.assurance`) is derived at answer delivery by `assurance_from_run` from the run's own recorded claim and evidence results; the full rule is in the `mode` glossary row.  Its `inspect` payload carries, in `details` order, the Planner-format `input_prompt` and `unprocessed_output` first, then `requirement_audit` (the per-step audit entries), `claims`, `unverified_steps`, `missing_steps`, `plan_blocked` and `assurance`.

## 6. Decision and failure contracts

### 6.1 Decision contracts

| Subject | Decision input | Decision result | State effect | Failure or ambiguity behavior | Evidence |
|---|---|---|---|---|---|
| Mode decision | Requested mode and source availability | Proceed or inform | Writes resolved `Mode` and note. | A scientific request without the required source is informed rather than silently treated as verified. | `mode_router.py`; ADR-0030 |
| Safety guard | Request text | `safe` or `unsafe` | Writes `guard_decision`. | Processing failure uses the guard's deterministic `safe` fallback. | `guard.py`; `guard_router.py` |
| Entry route | Request and conversation | `chat`, `continue`, or `task` | Writes `RouteSchema`; chat may write the inline answer; continue/task proceed through `ResetState`. | Defaults to `continue`; forced chat ignores a stale route and requires a non-empty answer; continue preserves bounded evidence, task resets it. | `route_decision.py`; `reset_state.py`; `test_route_decision.py`; ADR-0054 |
| Planner status | Authored plan | `chat`, `needs_input`, `unplannable`, or `in_progress` | Writes the complete plan and related run signals. | Invalid or exhausted planning becomes `unplannable` with a failure reason; budget exhaustion can become `needs_input`. | `planner.py`; ADR-0035 |
| Binder selection | Group plan, tools, prior feedback | Usable call, deliberate failure, or empty glitch | Writes tool calls and, on deliberate failure, a synthetic error and replan reason. | Empty glitch retries within budget; deliberate failure escalates immediately to Planner. | `_picker_router`; ADR-0035 update |
| Tool triage | Tool results and retry counts | `retry`, `evaluate`, or `replan` | Reads state; count updates occur in the caller callback, not the path function. | Per-step errors retry while within budget and otherwise replan. | `triage_router.py` |
| Review response | Human action and feedback | Approve, revise, or cancel | Approval resolves review steps; revision writes feedback; cancellation sets `user_cancelled`. | Revision without feedback receives the fixed non-empty revision prompt. | `await_human.py`; ADR-0051 |
| Input response | User answers or cancellation | Planner re-entry or cancellation | Writes `human_input` or `user_cancelled`. | Missing answers remain empty rather than inventing facts. | `await_human.py`; ADR-0046 |
| Evaluator verdict | Batch outcome and criteria | Per-step verdict plus optional overall outcome | Updates plan statuses, counters, evaluation, and failure or replan signals. | Empty or inconsistent results are retried and then fail closed according to the consistency rules. | `operational_evaluator.py`; control-flow note |
| Review progress | Work since last review | Generate or skip digest | Writes `review_progress` only when work exists. | A skipped or empty digest does not create stale progress. | `review_progress.py` |
| Command handoff | Command result route | Terminal, `init`, or `compact` | Writes `command_route`. | Unknown or unavailable commands produce a direct reply instead of an invalid handoff. | `commands/graph.py`; session-command note |

### 6.2 Failure and fallback contracts

| Failure | Detection point | Contractual response | State effect | Evidence |
|---|---|---|---|---|
| Safety model produces no usable result | Guard processing | Return the deterministic safe fallback. | `guard_decision` remains safe. | `guard.py` |
| Route output is absent or invalid | Route schema and forced-chat validation | Use the fail-closed continue route; on a forced-chat retry, reject and retry the model. | Invalid forced chat does not enter the task path accidentally. | `route_decision.py`; `test_route_decision.py` |
| Plan violates structure or tool-access rules | Planner validation | Retry with validation feedback; after the bounded retry budget, fail closed as unplannable. | Failure reason is written and no invalid plan is executed. | `planner.py`; `test_planner.py` |
| Planner cannot produce a viable plan | Planner result | Emit `unplannable` and explain the cause. | `failure_reason` is written; the answer composer explains failure. | `planner.py`; control-flow note |
| Binder cannot bind a suggested tool | Binder normalization | Record one empty-tool failure with a reason and escalate to Planner. | Synthetic error, step output, and replan reason are written; no unplanned tool is substituted. | `_record_picker_failure`; ADR-0035 update |
| Binder emits an empty or malformed selection | Binder normalization | Retry the same planned tool group within the picker budget, then escalate. | Attempt counter advances; no server call occurs. | `_picker_router`; `tools_picker.py` |
| Tool call is denied by access or path policy | Pre-dispatch gate | Return a non-halting synthetic error and follow normal triage. | The MCP server is not invoked. | `mcp-permissions.md`; ADR-0007/0037 |
| Tool execution fails | Post-dispatch result | Triage per originating step: retry within budget or replan. | Tool result, step output, retry count, and possibly replan reason are updated. | `triage_router.py`; control-flow note |
| Reasoning model returns no conclusion | Reasoning processing | Emit the explicit no-conclusion fallback marker; do not answer the user from this node. | The step remains subject to evaluator handling. | `reasoning.py` |
| Evaluator returns an empty or inconsistent result | Evaluator validation and state consistency checks | Retry with feedback; then apply the documented fail-closed route. | Empty evaluation escalates to replan; inconsistent plan completion cannot silently discard pending work. | `operational_evaluator.py`; control-flow note |
| Review revision has no feedback | Review response | Write the fixed request to revise the plan. | `human_feedback` remains non-empty so the router selects Planner. | `await_human.py` |
| User cancels a review or input | HITL response | Mark the plan `user_cancelled` and route to `Cancelled`. | Remaining steps do not execute. | `await_human.py`; ADR-0046 |
| Memory summary is blank | Summarizer update | Preserve the prior summary and cursors. | No state is erased by an unusable summary. | `summarise_memory.py`; `test_nodes_memory.py` |
| Final answer synthesis is blank | Answer composer | Use the deterministic success or failure fallback. | `message_for_user` remains non-empty; failure persists no artefact. | `answer_from_results.py`; `test_answer_from_results.py` |
| Final response is blank | `AnswerUser` | Substitute the delivery node's non-empty retry message. | The user never receives a blank final reply. | `answer_user.py` |
| Review step has no pending work after it | Router defensive check | Resolve it as plan completion rather than pausing a pointless gate. | No review interrupt is created. | `_next_dispatch`; ADR-0051 |

## 7. Conditional-edge router contracts

A router is a transition-time path function. Unless explicitly noted, it does not write graph state. A router may emit progress or inspection data, but that is not a state update. The route labels below are exact and must match the `path_map` keys in `klea_agent.py`.

### 7.1 Router ownership summary

| Router | Kind | Primary implementation | State effect |
|---|---|---|---|
| `_command_router` | Entry path function | `klea_agent.py` | None |
| `command_query_router` | Command-query path function | `commands/graph.py` and command routing code | None |
| `command_route_router` | Command-result path function | `commands/graph.py` | None |
| `_mode_router_node` | Mode path function | `klea_agent.py` | None |
| `GuardRouterNode.execute` | Router node | `guard_router.py` | None; emits progress only |
| `_route_decision_router` | Route path function | `klea_agent.py` | None |
| `_reset_router` | Reset path function | `klea_agent.py` | None |
| `_planner_router` | Planner path function | `klea_agent.py` | None |
| `_review_router` | Review path function | `klea_agent.py` | None |
| `_await_human_router` | Human-input path function | `klea_agent.py` | None |
| `_picker_router` | Binder path function | `klea_agent.py` | None |
| `TriageRouter.execute` | Router node | `triage_router.py` | None; the caller callback may update retry counts |
| `_evaluation_router` | Evaluation path function | `klea_agent.py` | None |

### 7.2 Entry and command routers

#### `_command_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Query has valid command syntax | `command` | `Running command` | None | `klea_agent.py`; `commands/graph.py` |
| Query is not a command | `continue` | `Determining mode` | None | `klea_agent.py`; `commands/graph.py` |

#### `command_query_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Query has valid command syntax | `command` | `Running command` | None | `commands/graph.py`; `test_commands.py` |
| Query is not a command | `continue` | `Determining mode` | None | `commands/graph.py`; `klea_agent.py` |

#### `command_route_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Command result route is empty | empty-string label | `END` | None | `commands/graph.py`; `klea_agent.py` |
| Command result route is `init` | `init` | `Determining mode` | None | `commands/graph.py`; `klea_agent.py` |
| Command result route is `compact` and memory is enabled | `compact` | `Compacting memory` | None | `commands/graph.py`; `klea_agent.py` |

The empty command route is represented by the empty-string key and maps to `END`; it is not an application-node label. Unknown or unavailable commands do not create an invalid handoff.

#### `_mode_router_node`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| `mode.note` is empty | `proceed` | `Checking safety` | None | `klea_agent.py`; `mode_router.py` |
| `mode.note` is non-empty | `inform` | `Informing about mode` | None | `klea_agent.py`; `mode_router.py` |

#### `GuardRouterNode.execute`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Guard decision is safe | `safe` | `Deciding route` | None; emits progress only | `guard_router.py`; `klea_agent.py` |
| Guard decision is unsafe | `unsafe` | `Declining query` | None; emits progress only | `guard_router.py`; `klea_agent.py` |

#### `_route_decision_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Normal route is chat, or a forced-chat plan status selects chat | `chat` | `Preparing response` | None | `klea_agent.py`; `route_decision.py` |
| Normal route is continue (default) | `continue` | `Resetting state` | None | `klea_agent.py`; `route_decision.py` |
| Normal route is task | `task` | `Resetting state` | None | `klea_agent.py`; `route_decision.py` |

### 7.3 Planner and human-interrupt routers

#### `_reset_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Resolved mode is scientific | `Retrieving evidence` | `Retrieving evidence` | None | `klea_agent.py`; `test_scientific_graph_wiring.py` |
| Resolved mode is general (or unset) | `Planning` | `Planning` | None | `klea_agent.py`; `test_general_path_graph.py` |

`_reset_router` replaces the previously unconditional `Resetting state -> Planning` edge. In scientific mode it sends the run through the deterministic pre-plan coverage call on `Retrieving evidence` before `Planning` (ADR-0065, section 9.2); the general path keeps the direct edge to `Planning`.

#### `_evidence_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Scientific mode and no runnable batch (pre-plan coverage call) | `planner` | `Planning` | None | `klea_agent.py`; `test_scientific_graph_wiring.py` |
| Batch's step kind is reasoning | `reasoning` | `Reasoning` | None | `klea_agent.py`; `test_scientific_graph_wiring.py` |
| Any other batch (tool step, or general-mode stub) | `tool` | `Binding tool calls` | None | `klea_agent.py`; `test_general_path_graph.py` |

`_evidence_router` tells the pre-plan coverage entry from a scientific-mode gate entry with `_scientific_mode(state) and not _has_runnable_batch(state)`; a gate entry always carries a runnable batch, so the pre-plan branch never steals a gate route and the general path is unaffected.

#### `_planner_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Plan status is unplannable | `failure` | `Composing answer` | None | `klea_agent.py`; `planner.py` |
| Plan status is chat | `chat` | `Deciding route` | None | `klea_agent.py`; `planner.py` |
| Plan status is needs input | `needs_input` | `Awaiting input` | None | `klea_agent.py`; `planner.py` |
| Plan status is completed | `plan_done` | `Composing answer` | None | `klea_agent.py`; `operational_evaluator.py` |
| Frontier begins with a review step | `review` | `Preparing review` | None | `klea_agent.py`; `review_progress.py` |
| Frontier begins with a tool step | `tool` | `Binding tool calls` | None | `klea_agent.py`; `tool_call_binder.py` |
| Frontier begins with a reasoning step | `reasoning` | `Reasoning` | None | `klea_agent.py`; `reasoning.py` |
| Frontier is empty: a failed step blocks pending work | `need_replan` | `Planning` | None; the reason is already set by the Evaluator | `klea_agent.py`; `operational_evaluator.py` |
| Frontier is empty: pending work remains blocked | `need_replan` | `Planning` | None | `klea_agent.py` |
| Frontier is empty and every step is resolved (done or skipped) | `plan_done` | `Composing answer` | None | `klea_agent.py` |
| Frontier is empty and the plan has no steps | `failure` | `Composing answer` | None | `klea_agent.py` |

An empty frontier on an `in_progress` plan is not, by itself, a failure. For a
plan with no runnable step left, an unresolved (failed) step blocking pending
dependants, or pending work behind an unmet dependency, the router re-enters the
Planner with `need_replan`: the Planner is the sole authority over the plan and
resolves or re-authors the blocking step (the `Planning` self-loop is the same as
the `bind_next` and `review` self-loops). A plan whose steps are all `done` or
`skipped` proceeds to the answer instead. Only a structurally empty plan fails
closed. Re-entry is bounded by the Planner's deterministic automated-replan
budget, so this route cannot loop without terminating.

#### `_review_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Plan was cancelled | `cancelled` | `Cancelled` | None | `klea_agent.py`; `await_human.py` |
| Revision feedback is present | `planner` | `Planning` | None | `klea_agent.py`; `await_human.py` |
| Approval and next frontier is a tool step | `tool` | `Binding tool calls` | None | `klea_agent.py`; `tool_call_binder.py` |
| Approval and next frontier is a reasoning step | `reasoning` | `Reasoning` | None | `klea_agent.py`; `reasoning.py` |
| Approval and next frontier is another review | `review` | `Preparing review` | None | `klea_agent.py`; `review_progress.py` |
| Approval and no step remains | `plan_done` | `Composing answer` | None | `klea_agent.py`; `operational_evaluator.py` |

#### `_await_human_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Plan was cancelled | `cancelled` | `Cancelled` | None | `klea_agent.py`; `await_human.py` |
| Input was supplied | `planner` | `Planning` | None | `klea_agent.py`; `await_human.py` |

`Awaiting review` and `Awaiting input` use separate graph instances even though their response handling is implemented by the same shared `await_human.py` module. Review feedback selects `_review_router`; input answers select `_await_human_router`.

### 7.4 Work-loop routers

#### `_picker_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| A usable call exists and another batch step is unbound | `bind_next` | `Binding tool calls` | None | `klea_agent.py`; `tools_picker.py` |
| All batch steps are bound | `dispatch` | `Running tools` | None | `klea_agent.py`; `tools_picker.py` |
| Selection is empty and the retry budget remains | `retry_picker` | `Binding tool calls` | None | `klea_agent.py`; `tools_picker.py` |
| Deliberate failure or retry budget exhausted | `replan` | `Planning` | None | `klea_agent.py`; `tools_picker.py` |

#### `TriageRouter.execute`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Every errored step is within its retry budget | `retry` | `Binding tool calls` | None; the caller callback already updated counts | `triage_router.py`; `klea_agent.py` |
| No tool error occurred | `evaluate` | `Evaluating` | None; emits progress and inspection data | `triage_router.py`; `klea_agent.py` |
| Any errored step is over budget | `replan` | `Planning` | None; emits progress and inspection data | `triage_router.py`; `klea_agent.py` |

#### `_evaluation_router`

| Condition | Exact route label | Target | State effect | Evidence |
|---|---|---|---|---|
| Plan status is completed | `plan_done` | `Composing answer` | None | `klea_agent.py`; `operational_evaluator.py` |
| Plan status is aborted | `abort` | `Composing answer` | None | `klea_agent.py`; `operational_evaluator.py` |
| A replan reason is present | `need_replan` | `Planning` | None | `klea_agent.py`; `operational_evaluator.py` |
| Next frontier is a tool step | `tool` | `Binding tool calls` | None | `klea_agent.py`; `tool_call_binder.py` |
| Next frontier is a reasoning step | `reasoning` | `Reasoning` | None | `klea_agent.py`; `reasoning.py` |
| Next frontier is a review step | `review` | `Preparing review` | None | `klea_agent.py`; `review_progress.py` |

## 8. Traceability index

### 8.1 Registered nodes

| Exact label | Primary implementation | Regression coverage | Architectural or topology reference |
|---|---|---|---|
| `Initializing` | [`init_graph.py`](../../agent_pkg/klea_agent/nodes/init_graph.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [Control flow](agent-general-path-control-flow.md) |
| `Determining mode` | [`mode_router.py`](../../agent_pkg/klea_agent/nodes/mode_router.py) | [`test_mode_router.py`](../../agent_pkg/tests/test_mode_router.py), [`test_mode_graph.py`](../../agent_pkg/tests/test_mode_graph.py) | [ADR-0030](../adr/0030-agent-operating-modes-and-assurance-levels.md) |
| `Informing about mode` | [`mode_router.py`](../../agent_pkg/klea_agent/nodes/mode_router.py) | [`test_mode_graph.py`](../../agent_pkg/tests/test_mode_graph.py) | [ADR-0030](../adr/0030-agent-operating-modes-and-assurance-levels.md) |
| `Running command` | [`command.py`](../../utils_pkg/klea_utils/nodes/command.py), [`commands.py`](../../agent_pkg/klea_agent/commands.py) | [`test_commands.py`](../../agent_pkg/tests/test_commands.py) | [ADR-0047](../adr/0047-session-command-framework.md), [Session commands](session-commands.md) |
| `Checking safety` | [`guard.py`](../../utils_pkg/klea_utils/nodes/guard.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [C4 agent component](c4-component-agent.md) |
| `Declining query` | [`fixed_answer.py`](../../utils_pkg/klea_utils/nodes/fixed_answer.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [C4 agent component](c4-component-agent.md) |
| `Deciding route` | [`route_decision.py`](../../agent_pkg/klea_agent/nodes/route_decision.py) | [`test_route_decision.py`](../../agent_pkg/tests/test_route_decision.py), [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md) |
| `Planning` | [`planner.py`](../../agent_pkg/klea_agent/nodes/planner.py) | [`test_planner.py`](../../agent_pkg/tests/test_planner.py), [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md), [ADR-0041](../adr/0041-plan-step-granularity-and-parallelism.md) |
| `Binding tool calls` | [`tool_call_binder.py`](../../agent_pkg/klea_agent/nodes/tool_call_binder.py), [`tools_picker.py`](../../utils_pkg/klea_utils/nodes/tools_picker.py) | [`test_tool_call_binder.py`](../../agent_pkg/tests/test_tool_call_binder.py), [`test_nodes_tools_picker.py`](../../utils_pkg/tests/test_nodes_tools_picker.py) | [ADR-0020](../adr/0020-unified-tool-caller.md), [ADR-0034](../adr/0034-tool-calling-mechanism.md) |
| `Running tools` | [`tools_caller.py`](../../utils_pkg/klea_utils/nodes/tools_caller.py), [`agent_tools_caller.py`](../../agent_pkg/klea_agent/nodes/agent_tools_caller.py) | [`test_nodes_tools_caller.py`](../../utils_pkg/tests/test_nodes_tools_caller.py), [`test_agent_tools_caller.py`](../../agent_pkg/tests/test_agent_tools_caller.py), [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [ADR-0020](../adr/0020-unified-tool-caller.md), [MCP permissions](mcp-permissions.md) |
| `Reasoning` | [`reasoning.py`](../../agent_pkg/klea_agent/nodes/reasoning.py) | [`test_reasoning.py`](../../agent_pkg/tests/test_reasoning.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md) |
| `Evaluating` | [`operational_evaluator.py`](../../agent_pkg/klea_agent/nodes/operational_evaluator.py) | [`test_operational_evaluator.py`](../../agent_pkg/tests/test_operational_evaluator.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md), [ADR-0041](../adr/0041-plan-step-granularity-and-parallelism.md) |
| `Preparing review` | [`review_progress.py`](../../agent_pkg/klea_agent/nodes/review_progress.py) | [`test_review_progress.py`](../../agent_pkg/tests/test_review_progress.py) | [ADR-0051](../adr/0051-review-as-plan-step.md) |
| `Composing answer` | [`answer_from_results.py`](../../agent_pkg/klea_agent/nodes/answer_from_results.py) | [`test_answer_from_results.py`](../../agent_pkg/tests/test_answer_from_results.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md) |
| `Preparing response` | [`answer_user.py`](../../agent_pkg/klea_agent/nodes/answer_user.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [C4 agent component](c4-component-agent.md) |
| `Awaiting review` | [`await_human.py`](../../agent_pkg/klea_agent/nodes/await_human.py) | [`test_await_human.py`](../../agent_pkg/tests/test_await_human.py) | [ADR-0046](../adr/0046-hitl-interrupt-resume.md), [ADR-0051](../adr/0051-review-as-plan-step.md) |
| `Awaiting input` | [`await_human.py`](../../agent_pkg/klea_agent/nodes/await_human.py) | [`test_await_human.py`](../../agent_pkg/tests/test_await_human.py) | [ADR-0046](../adr/0046-hitl-interrupt-resume.md) |
| `Cancelled` | [`fixed_answer.py`](../../utils_pkg/klea_utils/nodes/fixed_answer.py) | [`test_await_human.py`](../../agent_pkg/tests/test_await_human.py) | [ADR-0046](../adr/0046-hitl-interrupt-resume.md) |
| `Summarizing history` | [`summarise_memory.py`](../../utils_pkg/klea_utils/nodes/summarise_memory.py) | [`test_nodes_memory.py`](../../utils_pkg/tests/test_nodes_memory.py) | [ADR-0018](../adr/0018-conversation-memory.md) |
| `Compacting memory` | [`summarise_memory.py`](../../utils_pkg/klea_utils/nodes/summarise_memory.py) | [`test_commands.py`](../../agent_pkg/tests/test_commands.py), [`test_nodes_memory.py`](../../utils_pkg/tests/test_nodes_memory.py) | [ADR-0047](../adr/0047-session-command-framework.md), [Session commands](session-commands.md) |

### 8.2 Supporting contracts and routers

| Subject | Primary implementation | Regression coverage | Architectural or topology reference |
|---|---|---|---|
| State channels | [`schemas.py`](../../agent_pkg/klea_agent/schemas.py), [`state.py`](../../utils_pkg/klea_utils/graph/state.py) | [`test_schemas.py`](../../agent_pkg/tests/test_schemas.py), [`test_graph_state.py`](../../utils_pkg/tests/test_graph_state.py) | [ADR-0032](../adr/0032-graph-context-events-and-state-ownership.md) |
| Conditional-edge mechanism | [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [Graph routing](graph-routing.md), [ADR-0047](../adr/0047-session-command-framework.md) |
| Prompt-variable conventions | LLM node `_get_prompt_variables` methods | Prompt and schema hygiene tests under [`utils_pkg/tests`](../../utils_pkg/tests) | [Prompt conventions](prompt-conventions.md) |
| Generated topology | [`klea-agent-lang-graph.mmd`](../../agent_pkg/example-configs/klea-agent-lang-graph.mmd) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [C4 agent component](c4-component-agent.md), [Graph routing](graph-routing.md) |
| Command routers | [`commands/graph.py`](../../agent_pkg/klea_agent/commands/graph.py), [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py) | [`test_commands.py`](../../agent_pkg/tests/test_commands.py) | [Session commands](session-commands.md), [ADR-0047](../adr/0047-session-command-framework.md) |
| Mode and route routers | [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py) | [`test_mode_graph.py`](../../agent_pkg/tests/test_mode_graph.py), [`test_route_decision.py`](../../agent_pkg/tests/test_route_decision.py) | [ADR-0030](../adr/0030-agent-operating-modes-and-assurance-levels.md), [ADR-0035](../adr/0035-general-operational-agent-path.md) |
| Guard and triage routers | [`guard_router.py`](../../utils_pkg/klea_utils/nodes/guard_router.py), [`triage_router.py`](../../utils_pkg/klea_utils/nodes/triage_router.py) | [`test_general_path_graph.py`](../../agent_pkg/tests/test_general_path_graph.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md) |
| Planner, review, and input routers | [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py), [`await_human.py`](../../agent_pkg/klea_agent/nodes/await_human.py) | [`test_planner.py`](../../agent_pkg/tests/test_planner.py), [`test_await_human.py`](../../agent_pkg/tests/test_await_human.py) | [ADR-0046](../adr/0046-hitl-interrupt-resume.md), [ADR-0051](../adr/0051-review-as-plan-step.md) |
| Picker and evaluation routers | [`klea_agent.py`](../../agent_pkg/klea_agent/klea_agent.py), [`tools_picker.py`](../../utils_pkg/klea_utils/nodes/tools_picker.py) | [`test_nodes_tools_picker.py`](../../utils_pkg/tests/test_nodes_tools_picker.py), [`test_operational_evaluator.py`](../../agent_pkg/tests/test_operational_evaluator.py) | [ADR-0035](../adr/0035-general-operational-agent-path.md), [ADR-0041](../adr/0041-plan-step-granularity-and-parallelism.md) |

## 9. Synchronization rules

### 9.1 Mandatory update sets

| Change | Required synchronized artifacts |
|---|---|
| Add, remove, or rename a registered node label | `klea_agent.py`, this document's inventory and node section, graph tests, generated `klea-agent-lang-graph.mmd`, [C4 agent component](c4-component-agent.md), and [control flow](agent-general-path-control-flow.md). |
| Add, remove, or rename an edge or route label | The relevant path function and `path_map`, router contract tables, graph tests, generated Mermaid artifact, C4 diagram, control-flow note, and [graph-routing.md](graph-routing.md) when the routing mechanism changes. |
| Change a state field type, default, validator, or reducer | The defining schema, state-channel glossary, affected node input/output tables, prompt variables, schema/state tests, and relevant ADR or system note. |
| Change a node's prompt input or requiredness | The node's `_get_prompt_variables`, its system/user prompt files, this contract, prompt rendering tests, and [prompt-conventions.md](prompt-conventions.md) when the convention changes. |
| Change a node's output or fallback | The node implementation, its state update table, focused unit tests, this contract's decision/failure tables, and downstream consumers that rely on the old fallback. |
| Change a route label or path-map target | All direct uses of the label in conditional edges, path-function tests, graph topology tests, generated Mermaid artifact, C4 diagram, and control-flow note. |
| Change a shared node in `klea_utils` | The shared node tests, every consuming app's use of that node, this contract, and the RAG contract if the shared behavior is also used there. |
| Change HITL request or response semantics | Agent and shared AwaitHuman implementation, API/stream contract tests, `ReviewResponse`, this contract, ADR-0046, and ADR-0051 where review semantics changed. |
| Change a tool disclosure, binding, or permission rule | Planner/binder/caller implementations, tool and permission tests, relevant ADRs, and the tool-related portions of this contract. |
| Change memory or artifact lifetime | State schema, initialization/actor reset behavior, summarizer tests, this contract's glossary and node contracts, and the control-flow persistence section. |
| Distinguish or rename the automatic and forced memory instances | Command routing, both graph registrations, memory and command tests, this contract's glossary and node sections, topology artifacts, and ADR-0047 where command behavior changed. |

### 9.2 Diagram and contract rules

1. The generated Mermaid artifact is a topology artifact. Regenerate it from the compiled graph; do not use it as the source for field-level claims.
2. The explicit C4 component diagram may augment topology with supporting components and external interactions, but its node labels and edges must be checked against the compiled graph.
3. A topology edge does not imply that a node writes every field visible to its successor. Field ownership remains defined by the node's update contract.
4. A prompt variable does not imply a state field, and a state field does not imply that it is rendered into a prompt.
5. An inspection event is not a graph-state update unless the node explicitly returns that field in its state update.
6. A conditional-edge router is not a registered node unless `_create_graph` registers it with `add_node`.
7. A route label is a transition contract and must not be changed without updating its exact `path_map` key.
8. The empty command route is represented by the empty-string label and maps to `END`; it is not an application node label.
9. Shared implementations do not erase instance identity. `Awaiting review` and `Awaiting input` are distinct instances, and `Summarizing history` and `Compacting memory` are distinct instances.

### 9.3 Review checklist

Before accepting a graph or node-contract change, verify that:

- every registered label appears exactly once in the inventory and has one detailed node section;
- every conditional-edge label appears in the router contract tables and in the corresponding `path_map`;
- every input and output table names type, origin or kind, requiredness, write timing, effect or downstream purpose, fallback or lifetime and clearing, validation where applicable, and source evidence;
- the state-channel glossary and the defining schema agree on names and types;
- the generated topology, explicit C4 diagram, and control-flow note use the same exact labels;
- focused tests cover changed routing, fallback, and state-update behavior;
- no statement relies only on a historical `.agents` note;
- no unsupported runtime, provider, or UI behavior has been added.

## 10. Claim boundary

This document records contracts visible in the cited source, tests, and architecture documents. It does not claim that an LLM always follows a prompt, that a tool always succeeds, that a graph run always reaches a particular route, or that an interface always renders a stream event. Those are runtime outcomes and must not be encoded as node-contract guarantees.

## Path-check and HITL state

### New `BaseGraphSchema` fields

- `path_check_mode`: `strict` | `declared` | `off`, default `strict`.
- `path_check_stance`: `deny` | `allow`, default `deny`.
- `hitl_enabled`: bool, default `True`.

All three default to the fail-closed value.

### Seeding (`InitGraphState`)

`InitGraphState` seeds the three fields once per run.  Precedence is: the
process-level ceiling (environment variable or serve flag), then the
checkpointed session value, then the default.  The ceiling is re-asserted
every turn, so a checkpointed value can never loosen it; a carried value
above the ceiling is clamped back to it.

### `AwaitHuman` when HITL is off

The node exposes two hooks.  `_hitl_enabled(state)` returns
`getattr(state, "hitl_enabled", True)`.  `_on_hitl_off(state, payload)`
returns `None` when HITL is on; when it is off the node auto-replies instead
of interrupting.

- `kind="review"`: the review is auto-approved.  The plan is deep-copied, the
  `review_frontier()` steps are marked `done`, `status` becomes
  `in_progress`, `human_feedback_rounds` is incremented and
  `automated_plan_revisions` is reset to 0 -- mirroring `_apply_review`.
  `human_feedback`, `review_progress` and `replan_reason` stay empty, and the
  transcript gains the message
  `Auto-approved (no human available; HITL disabled).`  That text never enters
  `human_feedback`, which the Planner renders.
- `kind="input"`: every blocked step is answered with the verbatim template
  answer:

```
No human is available to answer questions (HITL is disabled). Do not ask further questions: proceed with your best judgement using the available tools, state your assumptions explicitly, and if the step is genuinely impossible mark it failed with the reason and finish with the best partial answer.
```

  The answers are mapped onto the blocked steps with the node's existing
  answer-mapping helper, `replan_reason` and `failure_reason` are cleared, and
  the rendered answers are appended to the transcript as a `HumanMessage`.

### Permission resolution per stance

Resolution fails closed.  With HITL off, the `deny` stance refuses a call
whose detected path is not permitted, while `allow` lets it proceed.  With
HITL on the stance is not consulted: an out-of-root path raises an approval
ask and the human decides.

### Budget exhaustion

When the plan-revision budget is exhausted and HITL is off, nobody can
approve a replan, so the Planner terminates instead of looping: the guard
returns the `unplannable` outcome rather than the `needs_input` guidance
step.
