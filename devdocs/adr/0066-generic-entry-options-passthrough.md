# ADR-0066: Generic entry-options passthrough for chat and evaluation entries

## Status

Accepted

## Date

2026-12-17

## Deciders

- Ankur Sinha

## Consulted

- none

## Informed

- none

## Context and Problem Statement

A Klea entry point sometimes has to select how a run starts: the agent accepts an
operating mode (ADR-0030) and a tool access level (ADR-0037), and an evaluation
harness needs to set the same values for every case it drives (ADR-0060).  Today
those values reach the graph through a small number of bespoke request fields
(the agent's `ChatPayload.mode` and `ChatPayload.access_level`), which has two
consequences:

1. every new per-run selection needs a new hand-written field on each app's
   payload model, its own validation, and its own hand-written forwarding into
   the graph's initial state;
2. an option a caller invents (a typo, or a value an app does not support)
   cannot be rejected generically, because nothing in the stack owns that check.

Rejection has to happen at the payload boundary.  `klea_utils/graph/base.py`
merges the caller's `extra_state` into the invocation with a plain
`dict.update`, and the graph state models ignore unknown keys, so an unknown
option is silently dropped rather than reported.  A fail-closed contract
therefore cannot live in the graph; it must live in the request schema, before
the run starts.

At the same time the same selection has to be reachable from the non-UI entry
points: `klea headless` runs one query, and `klea-eval` drives whole suites
against the backend.  Each of those today has no way to pass anything beyond
the query.

## Decision Drivers

- Fail-closed validation: an option an app does not declare, or a value it
  rejects, must be a request error, never a silently ignored key.
- One shared, app-agnostic mechanism: the validation rules are engine work, not
  app work, but the *set* of accepted options is app-specific (ADR-0031: apps
  own their API contract and UI composition).
- No forking of the shared chat plumbing: `chat_core.run_query` and
  `chat_core.stream_response` must keep their single `extra_state` seam.
- Keep the existing agent request fields working; they are already used by the
  web and TUI clients.
- One generic path for every entry point (server payload, headless CLI, eval
  harness), with no per-option sugar flags beyond what already exists.
- Reproducibility: on the evaluation side an option that changes a run's
  behaviour must enter the deterministic run identity (ADR-0057) and the stored
  run metadata (ADR-0059).

## Considered Options

1. **Per-app option tables over a shared, app-agnostic engine** (chosen).
2. **A generic command-list transport** -- send the options as session commands
   (ADR-0047), e.g. `/mode scientific`, in the request body.
3. **A shared `BaseChatPayload` in `klea_utils`** carrying the option fields
   every app would inherit.
4. **Derive the accepted option names from the graph state schema** (an
   allowlist reflected out of the state model).

## Decision Outcome

Chosen option 1: per-app option tables validated by one shared, app-agnostic
engine.

### The engine

New module `utils_pkg/klea_utils/api/options.py` (standard library only, no app
imports):

- `OptionSpec` -- a frozen dataclass holding `parse` (raw value -> validated
  value, raises `ValueError` on a bad value) and `to_extra_state` (validated
  value -> `extra_state` fragment);
- `OptionTable` -- the mapping of option name to `OptionSpec` one entry point
  accepts;
- `apply_options(options, table)` -- validates a request mapping against a
  table and returns the merged extras dict the caller hands to `chat_core` as
  `extra_state`.

`apply_options` treats `None` and `{}` as "no options", rejects a non-mapping,
rejects non-string keys, rejects an undeclared key (naming it and listing the
accepted ones), wraps a per-option parse failure with the option name, and
merges fragments with `dict.update`.  Every failure is a `ValueError`, which is
what a pydantic field validator needs to produce a 422.

### The 422 contract

Validation is payload-side only, because the graph boundary accepts any extra
key (see the problem statement).  Each app's `ChatPayload` gains
`options: dict[str, Any] = Field(default_factory=dict)` validated in a
`@field_validator("options")` that calls `apply_options` against that app's
table, so FastAPI answers its standard 422 with `detail[].loc == ["body",
"options"]` and the `ValueError` message naming the option.

The "options only on a plain query" rule is raised from the app's existing
model-level `_validate_action` (loc `["body"]`), beside the existing
action-exclusivity checks: non-empty `options` together with `resume`,
`interrupt_response` or `interrupt_cancel` is rejected.  An empty `options={}`
counts as absent.

### Per-app option tables

- **Agent** (`agent_pkg/klea_agent/api/chat.py`): `AGENT_OPTION_SPECS` declares
  `mode` (only `general` / `scientific`, mapped to `{"mode": {"requested":
  <value>}}`) and `access_level` (only `read_only` / `full`, mapped to
  `{"access_level": <value>}`).  The existing `mode` and `access_level` payload
  fields stay as sugar over the same table: the resolved extras are the
  field-derived extras updated with the options-derived ones, so an `options`
  entry overrides the equivalent field and a field and its option can never
  drift apart.  The `/query` and `/query/stream` route bodies are unchanged.
- **RAG** (`rag_pkg/klea_rag/api/chat.py`): `RAG_OPTION_SPECS` is empty, so any
  supplied key is rejected as unknown instead of being dropped.  RAG gains a
  small `_extra_state` and passes its result (or `None`) to `chat_core`; it
  gains no agent fields and no resume/interrupt machinery.

### Non-UI entry points

- **`klea headless`**: a repeatable `--option KEY=VALUE` flag, parsed before the
  server spawn attempt so bad input fails fast (missing `=`, empty key, empty
  value, duplicate key are usage errors; a value may itself contain `=`, and an
  entry is split on its first `=`).  The mapping is sent as a top-level
  `options` key on the `/query/stream` body (the shared SSE client already
  forwards its `extra` mapping there), and omitted entirely when no `--option`
  was given.
- **`klea-eval`**: a repeatable `--option KEY=VALUE` flag forwarded as
  suite-wide options to `run_suite`; a case may override them through
  `run_config.options` (validated by the case loader as a mapping of non-empty
  string keys to JSON scalars), and the merged set is resolved by one shared
  helper so the derived run id and the recorded metadata agree.  Options enter
  `identity._config_text` / `derive_run_id` / `derive_identity` under an
  `options` payload key, and are stored on `RunContext.options` and in
  `run.json` (`RunMetadata.options`).  The HTTP runner carries them in one
  top-level `options` mapping beside `client_context`, merged from its own
  runner-level options and the run context's.

An empty option set never enters the derived identity, so identifiers and run
artefacts of option-free runs stay byte-identical.

### Explicitly rejected

- **A shared `BaseChatPayload` in `klea_utils`** (option 3) is rejected: the
  request model is the app's API contract and belongs to the app (ADR-0031),
  and a shared base would grow every app's schema with each other app's
  fields.  Only the validation *engine* is shared, never the payload model.
- **A generic command-list transport** (option 2) is rejected: session commands
  mutate checkpointed session state and are ordered, idempotent-by-command
  operations with their own persistence rules (ADR-0047); an entry option is
  per-run initial state.  Reusing one transport for both would blur two
  contracts with different lifetimes and error semantics.
- **Deriving the allowlist from the graph state schema** (option 4) is
  rejected: the state models ignore unknown keys, so reflecting names out of
  them would expose internal state fields as a public request surface and couple
  every app's API contract to graph internals.  The accepted set must be
  declared, deliberately and explicitly, by the app.

## Consequences

### Positive

- Unknown options and bad values are rejected at the request boundary with a
  422 naming the offending key, instead of being silently dropped.
- One app-agnostic engine is unit-testable without any app, and each app's
  option table is a small, reviewable declaration.
- New per-run selections no longer need bespoke payload fields, validators and
  forwarding code; the sugar fields that already exist keep working and share
  one table with the generic path.
- Evaluation runs that differ only in entry options derive distinct run ids and
  record those options, so two runs under different modes never collide.
- Headless and evaluation users get the same capability the UI clients have,
  through one flag shape.

### Negative

- Every app must declare at least an (possibly empty) option table; an app that
  forgets to add a new option will reject it rather than pass it through.  This
  is the intended fail-closed behaviour.
- `options` is a second route into the graph's initial state beside the existing
  sugar fields, so a reader must know that options win over the fields.
- Evaluation runs gain one more result-affecting input, hence one more thing
  that changes a derived run id.

### Risks

- A caller that sends a typo (for example `mdoe`) now gets a 422 where it
  previously got a run with the option ignored.  Clients must surface the 422
  detail.

## More Information

- Engine: `utils_pkg/klea_utils/api/options.py`, tests
  `utils_pkg/tests/test_options.py`.
- Agent table and payload: `agent_pkg/klea_agent/api/chat.py`; headless flag:
  `agent_pkg/klea_agent/ui/cli.py`.
- RAG payload: `rag_pkg/klea_rag/api/chat.py`.
- Evaluation threading: `eval_pkg/klea_eval/{cases,identity,run_manager,results,
  pipeline,runners/http,ui/cli}.py`, tests
  `eval_pkg/tests/test_options_threading.py`.
- Related ADRs: ADR-0030 (operating modes), ADR-0031 (apps own their API and UI
  composition), ADR-0037 (tool access levels), ADR-0047 (session command
  framework), ADR-0057 (run manager isolation / deterministic identity),
  ADR-0059 (result storage), ADR-0060 (harness execution).
- Request/stream contract: `devdocs/system/api-sse-sequence.md`,
  `devdocs/system/streams.md`.
