# devdocs -- internal development notes

Internal development notes for the Klea team.  This folder is *for us*:
architecture research, design discussions, and decisions that guide future
implementation.  It is intentionally kept separate from `docs/`, which is
the public, user-facing documentation site.

Rules:

- One file per topic, `kebab-case.md` (e.g. `mcp-permissions.md`).
- Keep notes high-level: decisions, trade-offs, pointers to source and
  commits.  Omit routine work (git log has the step-by-step edits).
- ASCII-only text, matching the repo file conventions in `AGENTS.md`.
- When an idea here gets implemented, update the public `docs/` and
  `CHANGELOG.md` at that point -- not before.

Structure:

- `backlog.md` -- consolidated open-work backlog.  Add deferred items here
  (not only in `.agents/` session logs) so they survive across sessions.
- `system/` -- architecture and component contracts.  Mermaid diagrams
  and data-flow notes that explain how a subsystem works.  See
  `system/store-create.md` for ingestion.
- `system/diagrams/` -- generated image renderings of the Mermaid diagrams in
  `system/`.  These are committed build artifacts; regenerate them with
  `python scripts/render_mermaid.py` (see below).
- `adr/` -- Architecture Decision Records in MADR format, numbered as
  `NNNN-<slug>.md` (e.g. `0001-chunk-workers.md`) so they can be
  referenced by number.  Each file records one decision: context, options
  considered, outcome, and consequences.  See `adr/0001-chunk-workers.md`
  for the chunking/mass-ingestion decisions.  The template is
  `adr-template.md` at the `devdocs/` root.
- `.agents/` -- session logs (see `AGENTS.md`).

## Regenerating diagrams

The images under `system/diagrams/` are generated from the Mermaid sources in
this tree: the ```mermaid fenced blocks in `system/*.md` and any standalone
`.mmd` files.  Regenerate them with:

    python scripts/render_mermaid.py

The script discovers every diagram automatically, writes the extracted
`.mmd` sources to `build/mermaid/src/` (git-ignored) and the rendered images
to `devdocs/system/diagrams/`.  The output format is selected with
`--format`/`-f` (`png`, `svg`, `pdf`, `jpg`) and defaults to `png`.  Commit
the updated images alongside the source change.

## Model smoke test

`.github/workflows/model-smoke.yml` runs `pytest -m llmsmoke tests/test_llm_smoke.py` on each push to `development`, in one `ubuntu-latest` Python 3.14 job.  It pings one cheap model per provider family listed in `KLEA_SMOKE_MODELS`; the test also carries `localonly`, so standard runs skip it.

The workflow runs the test twice, once per process, because `KLEA_SMOKE_MODELS` is read at collection time and `OPENAI_API_KEY` is process-global:

- The OpenRouter run: the 9-id list from the workflow-level `KLEA_SMOKE_MODELS`, with `OPENROUTER_API_KEY` and `OPENAI_API_KEY` both taken from the OpenRouter repository secret (`secrets.OPENROUTER_API_KEY`).
- The direct-OpenAI run: `KLEA_SMOKE_MODELS="openai:gpt-6-luna"`, with `OPENAI_API_KEY` taken from the OpenAI repository secret (`secrets.OPENAI_API_KEY`).

## Index

| File | Topic |
|------|-------|
| `backlog.md` | Consolidated open-work backlog (HITL, agent path, tools, infra, UX, testing) |
| `rag-release-checklist.md` | Steps for a `klea_utils` / `klea_rag` PyPI release: version, changelog, TestPyPI smoke, then the tag |
| `utils-release-checklist.md` | Steps for a `klea_utils` PyPI release: semver / API care, TestPyPI smoke, consumer check, then the tag |
| `agent-release-checklist.md` | Steps for a `klea_agent` PyPI release: version, changelog, TestPyPI smoke, parallel TUI check, then the tag |
| `system/c4-system-context.md` | C4 model Level 1: system context diagram (whole Klea product as the system in scope) |
| `system/c4-container.md` | C4 model Level 2: container diagram (Klea packages/services, datastores, shared lib, and their interactions + external systems) |
| `system/store-create.md` | Store creation pipeline: chunk, store, build, worker isolation, and cache layout |
| `system/mcp-permissions.md` | Filesystem permissions for MCP tools: the current in-tool check, why it cannot cover third-party servers, and what opencode does instead |
| `system/session-mcp-context.md` | Runtime client context: TUI cwd/env/interpreter -> per-session bundled MCP server, validation, pool fingerprint, project-root fallback (ADR-0055) |
| `system/external-source-pools.md` | External source pools: the shared keyless-first provider-pool + sequential-fallback pattern (DOI resolver, web search, paper search) and each one's adaptations |
| `system/edit-format-strategy.md` | Edit-format strategy for coding tools: write (whole-file) + edit (search/replace) dual tools with model-guided selection |
| `system/agent-topology-literature-review.md` | Literature review: agent loop topology, cost-aware inference, planning/verification and small-model agency |
| `system/agent-evaluation-harness.md` | Planning note: Klea-specific task-level evaluation harness for comparing agent topologies on correctness and cost (not a general-purpose benchmark platform) |
| `system/eval-harness-run-guide.md` | Run guide: prerequisites, case JSONL format, validate/run/inspect/prune commands, deterministic run_id and --overwrite, troubleshooting |
| `system/agent-general-path-control-flow.md` | General-path control flow: nodes, failure triage, evaluator routing and escalation (ADR-0035 mechanics; companion to the C4 Agent component diagram) |
| `system/scientific-mode.md` | Scientific mode: design/status note -- settled agreements in section 9 (single-graph topology; routing-guaranteed evidence decision inside `Retrieving evidence`; `ClaimVerification` records with an optional `StoreClaimSource` locator and the `claim_verification` state key and their msgpack registration; bounded re-query loop capped at 2 re-retrievals; `Verifying claims` as the sole verdict writer with domain-correctness, claim-validity and evidence-requirement audit duties); ADR-0065 records the mechanism; scientific mode is complete and currently being tested, optimised and evaluated |
| `system/scientific-mode-plan.md` | Scientific mode: phased work plan -- ordered phases (docs hygiene, mode monotonicity gate, `Retrieving evidence`, verifier prompt and graph wiring, cannot-ground ask and assurance, frontend UX, `eval_pkg` harness, chat-route verifier) with scope, dependencies and exit criteria for the ADR-0065 work (implementation complete; currently being tested, optimised and evaluated) |
| `system/web-theming.md` | Web UI theming: design tokens, the `@layer overrides` cascade-layer contract, and semantic classes |
| `system/streams.md` | Streaming event catalogue: channels, event shapes, consumers (web/TUI), and known limitations |
| `system/api-sse-sequence.md` | API/SSE interaction sequences (C4 dynamic): bootstrap, `POST /query/stream`, and the RAG vs agent lifecycles with HITL/resume/cancel |
| `system/web-ui-testing.md` | Web (NiceGUI) UI testing: in-process user simulation, fake backend, per-package `tests/ui/web/` |
| `system/tui-testing.md` | TUI (Textual) testing: in-process `run_test()` pilot, fake backend, fixtures, gotchas |
| `system/file-tools.md` | File-tool contract and edge-case matrix: text/binary/encoding rules, `read_file` paging, known containment limits |
| `system/graph-resume.md` | Confirmed LangGraph fault-tolerance/resume semantics: what a node error preserves, `None`-input resume, edge cases |
| `system/graph-routing.md` | Graph routing: conditional-edge path functions vs LangGraph `Command(goto=...)`, and when `Command` is warranted |
| `system/session-commands.md` | Session commands: catalogue, the client/server split, and the per-command contract (ADR-0047) |
| `system/tui.md` | Terminal UI architecture and component contract: two-panel layout, one active session + picker, one-run model, invariants, web parity (ADR-0050) |
| `adr/0001-chunk-workers.md` | ADR-0001: Subprocess chunk workers and DOI-cache batching for large-corpus ingestion |
| `adr/0002-worker-retry.md` | ADR-0002: Retry worker batches that die with no results instead of marking them failed |
| `adr/0003-mcp-iserror-compliance.md` | ADR-0003: Strictly require MCP isError for tool execution failures |
| `adr/0004-bundled-stdio-server.md` | ADR-0004: Bundled stdio MCP server and tag-filterable tool filtering |
| `adr/0005-httpx-single-stack.md` | ADR-0005: Single HTTP stack on httpx with shared retry and lifespan session |
| `adr/0006-monorepo.md` | ADR-0006: Monorepo for all Klea packages |
| `adr/0007-mcp-permissions.md` | ADR-0007: Declarative path permissions with dual-layer check and deferred interactive policy |
| `adr/0008-always-retrieve.md` | ADR-0008: Always retrieve for RAG queries |
| `adr/0009-no-answer-fallback.md` | ADR-0009: Configurable fallback when no grounded answer can be generated |
| `adr/0010-guard-node.md` | ADR-0010: Cheap guard node for production deployments |
| `adr/0011-multiple-query-domains.md` | ADR-0011: Multiple query domains per RAG query |
| `adr/0012-bm25-hybrid.md` | ADR-0012: BM25 hybrid retrieval for exact string matches |
| `adr/0013-inspection-features.md` | ADR-0013: Inspection features for validating RAG output |
| `adr/0014-runtime-model-switching.md` | ADR-0014: Runtime per-request model switching with user-supplied API keys |
| `adr/0015-profile-env-config.md` | ADR-0015: Layered config via env file and profile-resolved JSON |
| `adr/0016-baselanggraph-orchestrator.md` | ADR-0016: BaseLangGraph as single model/MCP/VS orchestrator (Template Method) |
| `adr/0017-llm-invoke-retry.md` | ADR-0017: LLM invoke retry and token-window adaptation |
| `adr/0018-message-memory.md` | ADR-0018: Structured message memory for nodes |
| `adr/0019-shared-abstract-nodes.md` | ADR-0019: Shared abstract node hierarchy (Template Method for nodes) |
| `adr/0020-unified-tool-caller.md` | ADR-0020: Unified shared tool picker/caller for agent and RAG |
| `adr/0021-metadata-map.md` | ADR-0021: Compulsory metadata map with hierarchical folding |
| `adr/0022-filter-system.md` | ADR-0022: Filter system: declarative fields, per-domain scoping, dialect translation |
| `adr/0023-sqlite-checkpointer.md` | ADR-0023: SQLite checkpointer and session store for graph resumption |
| `adr/0024-file-gateway.md` | ADR-0024: File-gateway pattern for external-repository tools |
| `adr/0025-agent-topology.md` | ADR-0025: Agent loop topology: plan->explore->toolpick->observe->evaluate vs flat ReAct |
| `adr/0026-client-server.md` | ADR-0026: Client-server architecture over monolithic app |
| `adr/0027-doi-bibliographic-resolver.md` | ADR-0027: DOI/Bibliographic resolver: round-robin tiered cascade with disk cache |
| `adr/0028-prompt-cache.md` | ADR-0028: Prompt caching via stable system prefix and forward-stable conversation history |
| `adr/0029-agent-correctness-architecture.md` | ADR-0029: Agent correctness architecture: evidence, provenance and verification as architectural objects |
| `adr/0030-agent-operating-modes-and-assurance-levels.md` | ADR-0030: Agent operating modes and assurance levels |
| `adr/0031-apps-own-api-and-ui-composition.md` | ADR-0031: Apps own API contracts and UI composition; klea_utils is a components/helpers library |
| `adr/0032-graph-context-events-and-state-ownership.md` | ADR-0032: Graph-level context events and state ownership |
| `adr/0033-model-overrides-via-langgraph-runtime-context.md` | ADR-0033: Per-request model overrides via LangGraph Runtime context |
| `adr/0034-tool-calling-mechanism.md` | ADR-0034: Tool calling mechanism: prompt injection with structured emission (bind_tools rejected) |
| `adr/0035-general-operational-agent-path.md` | ADR-0035: General (operational) agent path: topology, plan evolution, failure signals and escalation |
| `adr/0036-grounding-enforcement-general-vs-scientific.md` | ADR-0036: Grounding enforcement: optional in general mode, mandatory in scientific mode |
| `adr/0037-tool-access-levels.md` | ADR-0037: Tool access levels (read_only \| full) from MCP annotations, with documented trust limits |
| `adr/0038-run-command-tool.md` | ADR-0038: General shell command tool (`run_command`): full-mode only, advisory path checking |
| `adr/0039-file-editing-tools.md` | ADR-0039: File editing tools: whole-file write plus exact search/replace with bounded replacer recovery |
| `adr/0040-stream-contract-inspect-tool-token.md` | ADR-0040: Stream contract: `inspect` events, chat-renderable `tool` events, gated `token` (amends ADR-0013) |
| `adr/0041-plan-step-granularity-and-parallelism.md` | ADR-0041: Plan step granularity, explicit dependencies and parallel step execution |
| `adr/0042-session-model-defaults-and-provider-credentials.md` | ADR-0042: Per-session model defaults and provider-scoped credentials |
| `adr/0043-graph-fault-tolerance-and-resume.md` | ADR-0043: Graph fault tolerance: transient retry, checkpoint resume, and cancellation (single active run per thread) |
| `adr/0044-dynamic-tool-call-schema.md` | ADR-0044: Strict-safe dynamic tool-call schema for the tools picker |
| `adr/0045-per-run-node-context.md` | ADR-0045: Per-run NodeContext replaces shared LLM node state |
| `adr/0046-hitl-interrupt-resume.md` | ADR-0046: Human-in-the-loop: interrupt and resume |
| `adr/0047-session-command-framework.md` | ADR-0047: Session command framework: a user-invoked command surface |
| `adr/0048-web-search-providers.md` | ADR-0048: Web search tool: keyless-first provider pool with sequential fallback |
| `adr/0049-paper-search-tool.md` | ADR-0049: Paper search tool: peer-reviewed-first scholarly source pool with preprint gating |
| `adr/0050-textual-tui.md` | ADR-0050: Terminal UI: a Textual client with a single active session |
| `adr/0051-review-as-plan-step.md` | ADR-0051: Plan review as a plan step |
| `adr/0052-cross-frontend-identity.md` | ADR-0052: Cross-frontend local identity |
| `adr/0053-per-session-project-root.md` | ADR-0053: Per-session project root |
| `adr/0054-cross-run-continuity.md` | ADR-0054: Cross-run continuity for "plan now, implement later" |
| `adr/0055-runtime-client-mcp-context.md` | ADR-0055: Runtime client context for the bundled MCP server |
| `adr/0056-test-case-format.md` | ADR-0056: Test Case Storage Format |
| `adr/0057-run-manager-isolation.md` | ADR-0057: Run Manager & Isolation |
| `adr/0058-metrics-collection-aggregation.md` | ADR-0058: Metrics Collection & Aggregation |
| `adr/0059-result-storage.md` | ADR-0059: Result Storage |
| `adr/0060-harness-execution.md` | ADR-0060: Harness Execution & Orchestration |
| `adr/0061-deterministic-only-scoring.md` | ADR-0061: Deterministic-only scoring |
| `adr/0062-klea-only-scope-exclusions.md` | ADR-0062: Klea-only evaluation harness scope exclusions |
| `adr/0063-skills-loading-and-discovery.md` | ADR-0063: Skills loading and discovery: dual invocation, precedence-ordered search paths, bodies as session state |
| `adr/0064-per-model-token-usage-ledger.md` | ADR-0064: Per-model token usage ledger |
| `adr/0065-scientific-evidence-and-claim-verification.md` | ADR-0065: Scientific mode: retrieval-side evidence decision and claim verification |
| `adr/0065-metadata-map-provenance-and-bibtex-merge.md` | ADR-0065: Metadata-map field provenance and BibTeX merge |
| `system/c4-component-rag.md` | C4 model Level 3: RAG component diagram (auto-generated Mermaid core + elk augmentation) |
| `system/c4-component-agent.md` | C4 model Level 3: Agent component diagram (graph nodes + supporting components, auto-generated Mermaid core + elk augmentation) |
| `system/c4-deployment.md` | C4 model Deployment: build-time vs local vs container platform (Docker with HuggingFace Spaces node) |
