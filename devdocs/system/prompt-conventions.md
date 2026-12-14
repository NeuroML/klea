# Prompt conventions for LLM nodes

Status: implemented convention.  Applies to every `BaseLLMNode` prompt
(`*_system.md` / `*_user.md`).  The `BaseLLMNode._optional_section` helper is
the mechanism.  Extend existing prompts to follow this contract rather than
inventing per-node patterns.

Last updated: 2026-10-02.

## Scope

All file-based prompts loaded by `BaseLLMNode`
(`utils_pkg/klea_utils/nodes/base.py`) across `klea_agent`, `klea_rag` and
`klea_utils`.  It governs how a node's `_get_prompt_variables` populates the
template.

## The problem

`ChatPromptTemplate` has no conditionals: every placeholder always renders.
So a template line like `Failure reason: {failure_reason}` produces an empty
label on the many calls where a failure reason does not apply.  Beyond a few
tokens, empty labels:

* invite a weak model to fill the slot (inventing a failure, a question, ...);
* distinguish nothing (is it absent, or did the renderer drop it?);
* dilute attention with irrelevant sections.

This project targets non-frontier and small models, where those effects are
stronger.

## The core principle

A prompt contains only information relevant to *this* invocation.  A field
with no content is either **represented by a sentinel** or **omitted
entirely, heading included** - never rendered as a label with an empty value.

## Rule 1 - Two tiers

* **System prompt (`*_system.md`)** - stable for a given node and
  configuration.  It describes the role, the rules, and every input the node
  may receive, including conditionality ("only meaningful when `outcome` is
  `failure`").  It carries no per-invocation content, so it stays the
  cacheable prefix (ADR-0028).
* **User prompt (`*_user.md`)** - per-invocation.  It carries the volatile
  data.  A conditional field appears only when it has content.  Every node
  provides one: a system-only request has no user message and is rejected by
  the Anthropic Messages API.

## Rule 2 - Required vs conditional fields

* **Required input** - always present; when empty it renders a sentinel.  The
  slot always exists and its emptiness is itself information (for example
  `observations`, `goal`, `plan`, `query`).
* **Conditional input** - present only when applicable; omitted (heading and
  body) otherwise.  For example `failure_reason`, `human_input`,
  `replan_reason`, `human_feedback`, `validation_feedback`, `picker_feedback`,
  `step_feedback`, `previous_plans_block`, `previous_work`.
* **Derived conditional input** - when a conditional field's source is empty
  but the condition that would populate it is derivable from state, the node
  may synthesise a short, deterministic value instead of omitting the section.
  For example, the Planner derives a `replan_reason` when the router re-enters
  planning without one because a failed step blocks pending work.  An
  explicitly supplied value always wins, and the derived text must never
  override or mask real feedback, user input, or validation feedback.

## Rule 3 - Mechanics: `_optional_section`

`ChatPromptTemplate` cannot branch, so the **node composes the whole section**
into one variable:

* the template has a bare placeholder on its own line, with no heading:
  `{field_block}`
* the node builds it with `self._optional_section(title, body)`, which returns
  `""` when `body` is empty, or `"## <title>\n\n<body>"` otherwise.

```python
variables["outcome_details"] = self._optional_section(
    "Outcome details", self._outcome_details(state)
)
```

`_optional_section` is part of the `BaseLLMNode` contract; do not hand-roll
the heading/empty check in a node.

### The Planner skill catalog block

The Planner's skill catalog is a worked example of Rule 2's conditional
input.  `_get_skill_catalog` builds the block from the metadata of the
skills discovery resolved -- `name` and `description` only, never a body --
and the node renders it through `_optional_section`.  The shared helpers
(`discover_skills`, `render_skill_catalog`) live in
`utils_pkg/klea_utils/skills/`; see `system/skills.md`.  When no skill is
available the heading and its body are omitted **together**; otherwise the
block lists one entry per skill.  The block is placed in the user prompt as
`skills_block`, not in the cacheable system prefix, because it changes per
invocation (Rule 1, Rule 5).  ASCII only: no Unicode dashes, arrows, or
ellipses.

## Rule 4 - Sentinels

* Missing scalar: `(none)`.
* Empty collection: `(no <items>)` (for example `(no observations)`,
  `(no artefacts)`).
* Use one spelling consistently within a prompt family.
* ASCII only (repository rule): no Unicode dashes, arrows, or ellipses.

Conditional fields must not use sentinels; omit them instead.  A sentinel is
only for a required slot whose absence is meaningful.

## Rule 5 - Cache

* Prefer the user prompt for volatile content.
* If volatile content must live in the system prompt, put it last (Rule 1
  exception).
* Omitting a conditional field from the user prompt is cache-neutral; never
  make the stable part of the system prompt conditional.

## Rule 6 - LLM output schemas are structure-only

A node's `output_schema` (the pydantic model passed to `with_structured_output`)
is **structure only**: field names, types, enums and defaults.  It carries **no
class docstring and no `Field(description=...)`**.

Pydantic emits a model's docstring as the JSON-schema `description` (and each
`Field(description=...)` verbatim), and that schema reaches the model twice:
`BaseLLMNode._format_output_schema_prompt` renders it into the system prompt
(only the root `title`/`description` are dropped, so nested models leak), and
`with_structured_output(..., method="json_schema")` sends it as the provider's
`response_format`.  Hand-written prose there duplicates the `*_system.md`
prompt and can silently **drift** from it, which misleads the model; it also
wastes tokens.

So, for an output model (and every model reachable from it):

* put the semantics in the node's `*_system.md`, not in the schema;
* keep developer notes (provenance, ADR references, rationale) in `#` comments
  above the class or field, never in a docstring/`description`;
* do not strip the schema of field names, enums or defaults - those are the
  contract.

Exception: the tools picker's per-run schema
(`klea_utils.mcp.call_schema.build_tool_call_schema`) generates field
descriptions from each MCP tool's `input_schema`.  Those are model-facing tool
documentation derived from the tool definition (a single source), not
hand-written prompt prose, so they are allowed.

Regression guard: `agent_pkg/tests/test_schemas.py`,
`rag_pkg/tests/test_schemas.py` and
`utils_pkg/tests/test_call_schema.py` assert every static output schema is
description-free.

Wire-level consequence: because tool calls travel as the provider's
`response_format` (above) and dispatch happens in a separate graph node,
Klea's requests never contain a native `tools` payload followed by an
assistant `tool_calls` turn.  The DeepSeek/Anthropic/OpenAI rule that reasoning
content (`reasoning_content`, thinking blocks, reasoning items) be echoed back
across tool-call turns therefore does not apply.  See the update clause in
`devdocs/adr/0034-tool-calling-mechanism.md` for the decision and the revisit
trigger.

## Rule 7 - LLM output schemas are strict-safe

An output schema must contain **no dynamic-key map** (`dict[...]`).  Such a
field becomes a JSON object with `additionalProperties`; provider strict modes
close it to `properties: {}, additionalProperties: false`, so the model is
grammar-constrained to emit `{}` and the field is useless (ADR-0044).  This is
not limited to the tools picker - any output schema can hit it (observed: the
Evaluator's verdict map and the RAG query generator's `filters`, both silently
`{}` on Anthropic).

* represent a dynamic collection as a **typed array** (`list[SomeModel]`) with
  an explicit identity field (for example `StepEvaluation.step_number`), not a
  map keyed by that identity;
* for a **per-deployment set of typed values**, build a per-run schema from the
  configured fields and override `_get_output_schema`: the tools picker via
  `klea_utils.mcp.call_schema.build_tool_call_schema`, the RAG query generator
  via `klea_utils.stores.query_schema.build_retrieval_query_schema`;
* keep any field the node **derives** (computes after the call, e.g. normalized
  DSL clauses) out of the output schema - it is not the model's to emit.

Regression guard: `utils_pkg/tests/test_schema_hygiene.py` discovers every LLM
output schema (and its nested models) across the packages and fails on a class
docstring, a `Field(description=...)`, or a `dict[...]` field.  Nodes that
override `_get_output_schema` are exempt (their generated schema is tested
separately).

## Checklist for a new or edited node

1. System prompt: stable; describe all inputs and any conditionality.
2. User prompt: required fields with sentinels; conditional fields as bare
   `{..._block}` placeholders.
3. `_get_prompt_variables`: compose each conditional block with
   `self._optional_section(...)`.
4. Tests: render with the optional fields empty and assert their headings are
   absent; render with content and assert they appear.

## Opt-in agent and model identity

A node that composes a **user-facing reply** can set
`include_model_identity = True` (a `BaseLLMNode` class attribute, default
`False`).  The base then reports both identities in the system prompt.

The constant agent line is prepended to the system prompt:

```
Agent: Klea
```

It comes from `KLEA_AGENT_NAME`/`_AGENT_IDENTITY` in
`klea_utils/nodes/base.py`.  Because it is identical across nodes, it belongs
to the cacheable system-prompt prefix (Rule 5).

The effective model line is appended after the stable prompt sections:

```
Model in use: <effective model>
```

It is resolved by `BaseLLMNode._effective_model_name()` (frozen node default >
per-run role override > graph/env default), so the model can answer "which
agent/model are you running" with the values that actually produced the reply.
Both lines are factual -- no prompt rule is needed -- and the model line is
omitted when no model is configured (the agent line remains).  Enabled on the
agent's `RouteDecision`/`AnswerFromResults`, the RAG `AnswerFromContext`, and
the shared `AnswerGeneral` (the user-facing reply nodes).

## Final answer guidance

For `AnswerFromResults`, lead with the user-relevant outcome and explain what
was accomplished using the goal, completed plan steps, observations and
artefacts as evidence.  Describe partial completion and remaining work when
relevant.  Do not narrate tool calls or execution chronology; summarize results
in the answer's own words, quoting a short excerpt only when requested or needed
to explain or substantiate the result.  Preserve the existing evidence boundary,
outcome handling and concise style.
