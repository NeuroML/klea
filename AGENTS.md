# AGENTS.md -- Klea monorepo

**NOTE:** `CLAUDE.md` is a symlink to this file (`CLAUDE.md -> AGENTS.md`).
Editing or writing to `CLAUDE.md` will overwrite `AGENTS.md` -- always edit
`AGENTS.md` directly.

**IMPORTANT: Read this entire file at the start of every session.** It contains
workflow, git conventions, session-log guidelines, and CLI patterns that must be
followed. Do not proceed until you have read every section below.

Multi-package Python project (setuptools + `setup.cfg`). Each `*_pkg/` is a
separate installable; `agent_pkg` and `rag_pkg` depend on `utils_pkg`.

## Workflow

This repo uses an incremental, review-driven workflow.  After each step of a
plan:
1. Apply the change.
2. Run the relevant verification (lint, typecheck, test, --help).
3. Stop and present the diff for review.
4. Wait for feedback before proceeding to the next step.

If the review requires changes, address them and loop back to step 2.  Only
move to the next step after explicit approval.

Verification in step 2 covers:
- Lint + format: `ruff check . --fix` and `ruff format .` (in the affected package)
- Type check: `ty check` (from repo root; `ty` alone prints usage)
- If a CLI entry point was modified: `<cli-name> --help` to confirm it starts
- If tests exist for the changed code: `pytest -v <test-path>`

### Constraints

- Only touch files directly relevant to the current micro-step (no drive-by refactoring).
- Do not modify existing tests to force a pass unless the review explicitly requests a test update.
- If a change touches the API contract, streaming events, graph wiring, node
  prompts, tool access, or web theming, update the matching `devdocs/system/*.md`
  in the same step (code -> devdocs map under Key references).

## Git conventions

- `git add --intent-to-add <new-file>` so new files appear in `git diff`.
- Never stage/commit without explicit user approval.
- Never run destructive Git commands (`git reset --hard`, `git clean -f`, stash drops) without confirmation.
- Show `git diff --stat` first, then full diff before committing so scope is clear at a glance.
- Conventional commit messages with issue numbers when applicable.

## Packages at a glance

| Dir | Package name | CLI entry |
|-----|-------------|-----------|
| `utils_pkg/` | `klea_utils` | -- (shared lib) |
| `agent_pkg/` | `klea_agent` | `klea`, `klea-serve` |
| `rag_pkg/` | `klea_rag` | `klea-rag`, `klea-rag-serve` |
| `eval_pkg/` | `klea-eval` | `klea-eval` |

`klea_agent` is the main application: a general-purpose research agent
(coding, workflows, analysis, hypothesis generation).  `klea_rag` is
primarily consumed by `klea_agent` (as a retrieval/RAG service).
The NeuroML MCP server (`neuroml_mcp`, CLI `nml-mcp`) now lives in its own
repository (`../neuroml_mcp`, https://github.com/NeuroML/neuroml_mcp) and
depends on `klea_utils`.
`klea_eval` is a Klea-only evaluation harness; its scope exclusions are
recorded in `devdocs/adr/0062-klea-only-scope-exclusions.md`.

Each has its own `AGENTS.md` with architecture details -- refer to those for
package-specific commands, node layout, and conventions.

## Commands

Use `uv` for all package operations; do not use `pip` when `uv` is
available. To detect whether an existing venv is uv-managed, look for a
`uv = <version>` key in `<venv>/pyvenv.cfg` (uv writes it on `uv venv`;
`python -m venv` does not).

```bash
# Dev install (editable, all packages)
uv pip install -r requirements-dev.txt

# Run all tests across packages (from repo root)
bash scripts/run_tests.sh        # pytest -v -n auto in each *_pkg/tests

# Single package test
# NOTE: pytest must be run from within a package directory, never from the
# repo root. Each package's pyproject.toml sets asyncio_mode="auto"; a
# root-level run skips that config, so async tests and fixtures error out.
# Only bash scripts/run_tests.sh is meant to be run from the repo root.
cd utils_pkg && pytest -v

# Run only tests that do NOT need an LLM (from within a package)
cd utils_pkg && pytest -m "not localonly"

# Lint + format
ruff check . --fix
ruff format .
ruff check . --select I --fix    # import sorting

# Type check
ty check

# Docs build
uv pip install -r requirements-docs.txt   # installs sphinx + furo + sphinxcontrib-typer
cd docs && make html                       # builds to docs/_build/html

# NOTE: the docs build needs sphinxcontrib-typer, which is only present if
# requirements-docs.txt is installed.  Without it, `make html` falls back to
# the system sphinx (which lacks the extension) and the `.. typer::` CLI
# reference pages fail to build.

# Pre-commit (CI gate)
pre-commit run --all-files
```

## CI flow

Three build workflows live in `.github/workflows/`.
`.github/workflows/ci.yml` (`Continuous builds`) handles pushes to main and
pull requests to main.  `.github/workflows/ci-development.yml`
(`Continuous builds (development)`) handles pushes to development and pull
requests to development, experimental, test*, feat* and fix* branches.  Both
callers delegate the actual build and test steps to
`.github/workflows/ci-run.yml`, a shared reusable workflow invoked via
`workflow_call` with `os` and `python-version` inputs, so the chain
`uv pip install` of `./utils_pkg[dev]`, `./rag_pkg[dev]`, `./agent_pkg[dev]`
and `./eval_pkg[dev]` -> `ollama pull qwen3:0.6b` and `ollama pull bge-m3` ->
`bash scripts/run_tests.sh` -> `ruff check . --exit-zero` is defined once.

Both callers run a single parallel matrix job on Python 3.14 only, with no
Ubuntu-first ordering and no `needs`-gated OS jobs: `ubuntu-latest` and
`windows-latest` run for every trigger, while `macos-latest` is added only for
pushes (including merges) to `refs/heads/main` in `ci.yml`, because hosted
macOS runners are unreliable.  `ci-development.yml` never sees a push to main,
so it runs Ubuntu and Windows only.  Other pushes do not run these workflows.

`.github/workflows/ruff.yml`: changed-files lint on PRs, on `ubuntu-latest`
only.

Windows installs only `utils_pkg`, `rag_pkg` and `agent_pkg` (no NEURON/nml-mcp)
and runs a reduced test set.

## Config & env loading

Both `KleaAgent` and `RAG` orchestrators load configuration via:
1. An env file (`k=v` format, path from `KLEA_AGENT_ENV_FILE` / `KLEA_RAG_ENV_FILE` or default `klea_agent.env` / `rag.env`)
2. A JSON config file selected by a *profile*: `--profile <name>` loads
   `<name>.json` from the current directory or the per-app config
   directory (platformdirs, honoring `XDG_CONFIG_HOME`).  The
   `KLEA_AGENT_APP_CONFIG_FILE` / `KLEA_RAG_APP_CONFIG_FILE` env var (or
   the same key in the env file) still picks the file when `--profile` is
   not given; `--profile template` scaffolds a new config into the CWD.

`ty.toml` adds `extra-paths` for all four packages so type-checking resolves
cross-package imports.

## Testing quirks

- Tests marked `localonly` require an LLM (and, for some, docling/HF model
  downloads).  They are NOT filtered out of the suite: `scripts/run_tests.sh`
  and CI run them against the models CI pulls (ollama `qwen3:0.6b` + `bge-m3`),
  and they self-skip only when the connection to the model backend fails.  Use
  `pytest -m "not localonly"` locally for a quick run without an LLM.
- `utils_pkg/tests/test_stores_retrieval.py` reads `STORES_TEST_CONFIG` env var (default `stores-tests.json`).
- MCP tests are asyncio + single-process; do **not** run with `-n auto` (uses `addopts = -n 1` in `pyproject.toml`).
- Web (NiceGUI) tests use NiceGUI's in-process user simulation (no
  browser/Selenium) with a canned fake backend; they live in
  `<pkg>/tests/ui/web/` and run under `-n auto` like the rest of the suite.
  See `devdocs/system/web-ui-testing.md`.
- All packages ignore `F403` and `F405` in ruff.
- Tests must pass on Linux, macOS and Windows: POSIX path and `~` assumptions are
  unsafe (Windows expands `~` from `USERPROFILE`, not `HOME`, so monkeypatch both
  when faking a home directory).  Avoid POSIX-only shell utilities, `pty`/`select`,
  and lock-file/permission assumptions.

## Key references

Copyright format: `# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>`

MCP tool auto-discovery: any function ending `_tool` is registered.

MCP server support + tool description guidance (docstring-first convention,
length/style, reusable template): `docs/developer-guides/writing-mcp-tools.rst`.

`BaseLangGraph` lives at `utils_pkg/klea_utils/graph/base.py` -- shared
setup -> MCP client -> vector stores -> compile graph template method.

Vector stores use URI-style paths: `chroma:/path/to/dir`, `qdrant:http://...`,
`pgvector:postgresql://...`.

Internal development notes live in `devdocs/` (see `devdocs/README.md`):
architecture and component contracts in `devdocs/system/` (Mermaid diagrams
and data-flow notes, e.g. `system/store-create.md`), Architecture Decision
Records in `devdocs/adr/` in MADR format numbered as `NNNN-<slug>.md`
(e.g. `adr/0001-chunk-workers.md` -- see `devdocs/adr-template.md`; use today's
date in YYYY-MM-DD format for the `Date:` field in the MADR header),
plus design research and TODO context.  The consolidated open-work backlog
is `devdocs/backlog.md` -- add deferred items there (not only in `.agents/`
session logs) so they survive across sessions.  Keep work-in-progress notes
out of the public `docs/` site; update `docs/` and `CHANGELOG.md` only when
the work is implemented.

When the code below changes, update the matching devdoc in the same change:

| Source of truth (code) | devdoc to keep in sync |
|------------------------|------------------------|
| `utils_pkg/klea_utils/api/{chat_core,sse,chat_common,runs,hitl}.py`, `{agent,rag}_pkg/*/api/chat.py` | `system/api-sse-sequence.md`, `system/streams.md` |
| `utils_pkg/klea_utils/api/options.py` | `system/api-sse-sequence.md`, ADR-0066 |
| `graph/base.py` (`run_graph_astream_events`, `context_snapshot`), `nodes/abstract.py`, `nodes/tools_caller.py` | `system/streams.md` |
| graph wiring in `{agent,rag}_pkg/*/{klea_agent,rag}.py` | `system/c4-component-{agent,rag}.md` (+ regenerated `.mmd`) |
| agent graph wiring and routing (`agent_pkg/klea_agent/klea_agent.py`), node implementations and prompt contracts (`agent_pkg/klea_agent/nodes/`), and state schemas (`agent_pkg/klea_agent/schemas.py`) | `devdocs/system/agent-node-contracts.md` |
| node prompts / `_optional_section` | `system/prompt-conventions.md` |
| `mcp/access.py` and MCP tool annotations | `system/mcp-permissions.md`, ADR-0037 |
| `mcp/tool_impls/*.py` and `mcp/server/bundled_tools.py` | `system/file-tools.md`, `system/mcp-permissions.md` |
| `biblio/doi.py`, `mcp/tool_impls/{search,papers}/*`, `mcp/tool_impls/user_agent.py` | `system/external-source-pools.md`, ADR-0027/0048/0049 |
| web UI theme tokens | `system/web-theming.md` |
| `commands/` (`common.py`, `graph.py`, `nodes/command.py`), `api/commands.py`, the web command component, node prompts | `system/session-commands.md`, `docs/components/commands.rst`, ADR-0047 |
| `utils_pkg/klea_utils/ui/tui/`, `{agent,rag}_pkg/*/ui/tui/`, `klea_utils/ui/{state,stream_events,client}.py` | `system/tui.md` (ADR-0050) |
| `utils_pkg/klea_utils/skills/` (`models.py`, `errors.py`, `frontmatter.py`, `discovery.py`, `loading.py`, `rendering.py`, `state.py`) | `system/skills.md`, ADR-0063 |
| `utils_pkg/klea_utils/stores/{ingestion,map_lint}.py`, `utils_pkg/klea_utils/biblio/{extract,provenance,bibtex,bib_match,bib_merge}.py`, `utils_pkg/klea_utils/ui/stores_create.py` | `system/store-create.md`, ADR-0065 |

Web UI theming (design tokens, the `@layer overrides` cascade-layer contract,
semantic classes): `devdocs/system/web-theming.md`.

LLM-node prompt conventions (required-vs-conditional fields, sentinels,
`_optional_section`, prompt-cache ordering): `devdocs/system/prompt-conventions.md`.
Read this before adding or editing a node prompt.

## Session continuity

`.agents/YYYY-MM-DD-HHMM.md` logs previous work, where YYYY-MM-DD is today's
date and HHMM is the time the session started (24-hour format) -- separate files
per session avoid merge conflicts when multiple sessions run the same day (see
`.agents/Readme.md` for template).
Read previous logs at session start; write one at session end.

Every log must record the authoring agent **and the model in use** (e.g.
`**Authoring agent:** opencode`, `**Model:** deepseek-v4-flash`).  This keeps
model attribution accurate when comparing outcomes across sessions.

Keep logs high-level -- decisions, architecture changes, outcomes only.
Git log has the step-by-step edits. Omit routine work.

## Versioning

- Version is tracked in each package's ``setup.cfg`` (``version`` field).
- ``klea_utils`` and ``klea_rag`` are published to PyPI; ``klea_agent``
  and ``klea-eval`` are not yet published.
- Pre-1.0 (0.x.y) releases: bump minor for new features, patch for bug fixes.
- When cutting a release:
  1. ``git tag v<version>`` and ``git push --tags``
  2. The OIDC trusted publisher workflow builds and publishes to PyPI
- After a release, bump to the next dev version in ``setup.cfg``.
- ``CHANGELOG.md`` is kept at the repo root, covering all packages.
  Entries are concise (one short bullet per user-visible change, no
  implementation detail), grouped as ``Breaking changes`` (first) /
  ``Added`` / ``Changed`` / ``Fixed`` / ``Dependencies``.

## File conventions

- Use ASCII-only text in code and documentation. No unicode dashes, arrows,
  ellipsis, or emoticons.  Generated data files (e.g.
  `metadata-map.template.json`, `.klea-cache/`) are exempt: they are UTF-8
  and may legitimately contain accented characters.
- Preserve existing comments (TODOs, FIXMEs, notes, etc.) -- never remove or
  edit comments that are unrelated to the immediate change being made.
- Custom error classes: cross-package errors live in `klea_utils/errors.py`;
  subpackage-specific errors go in a `<subpackage>/errors.py` module (e.g.
  `klea_utils/mcp/errors.py`), not defined inline in tool modules.

## HTTP conventions

- Prefer httpx for all HTTP client code. aiohttp has been removed across the
  repo and must not be reintroduced.
- Use the shared session helpers in `klea_utils` (`klea_utils/api/utils.py`
  `_make_retryer_httpx`, `klea_utils/mcp/lifespan.py`) rather than rolling
  per-module retry/backoff logic.
- Chat calls to OpenAI-compatible endpoints identify Klea with a
  `User-Agent: <app>/<version>` header (`klea-agent/...` / `klea-rag/...` via
  `klea_utils.llm.resolve_user_agent`) and send
  `x-opencode-session: <thread_id>` to opencode-hosted endpoints (routing and
  prompt-cache affinity). Provider specifics live behind
  `klea_utils.llm.apply_provider_overrides`; add a builder to
  `_PROVIDER_HEADER_BUILDERS` rather than branching in `build_config`.  A
  `custom:` model string may carry a full endpoint URL, whose path selects the
  wire API (`/chat/completions`, `/responses`, `/v1/messages`) via
  `klea_utils.llm.resolve_custom_endpoint`; a bare base URL defaults to OpenAI
  Chat Completions, and the headers are sent on both the `openai` and
  `anthropic` surfaces.
- Shared MCP tool implementations live in `klea_utils/mcp/tool_impls/`; apps wrap
  them into FastMCP tools and pass their httpx session via the lifespan
  context (key `http_session`, see `klea_utils.mcp.lifespan`). Tool tests use
  httpx-shaped fakes implementing the `SessionLike` protocol
  (`stream`/`get`).
- Shared MCP servers live in `klea_utils/mcp/server/`: the bundled tools
  server (`bundled.py` FastMCP instance + `bundled_tools.py` wrappers) is
  auto-launched by apps as a stdio subprocess (`python -m
  klea_utils.mcp.server.bundled`) and also exposed standalone via the
  `klea-mcp` CLI.  `BaseLangGraph._bundled_server_config()` builds its
  (config-filterable via tags) stdio entry; the effect/intent signal is
  carried by standard MCP tool annotations, not tags.

## Permissions conventions

- Filesystem tools gate their path arguments through
  `klea_utils.mcp.tool_impls.permission.check_path_access` with an explicit
  boundary (`project_root`, default cwd) and return a clear, non-halting
  error on denial; self-contained helpers use their own containment.
- Tool invocation is gated by the access level (`read_only` | `full`):
  classify tools with the standard MCP annotations and let
  `klea_utils.mcp.access` filter disclosure and gate dispatch.  `read_only`
  is fail-closed (an unannotated tool is not permitted).
- Klea-authored tools refuse to run as root by default, and every dispatched
  call has a wall-clock backstop.  Run untrusted commands under OS isolation.

See `devdocs/system/mcp-permissions.md` and ADRs 0007/0037/0038 for the
mechanisms, environment variables, and limits.

## CLI conventions

- Heavy imports (orchestrators, vector store backends, LLM libraries) must be
  deferred inside the function body of Typer commands, not at module level.
  Otherwise `--help` forces eager import of the entire dependency chain.
- Every deferred import must have a comment explaining *why* it is lazy, so the
  pattern is self-documenting for future maintainers.

## Logging conventions

- Add a module-level `logger = logging.getLogger(__name__)` to every new
  module, and log at appropriate levels at key points (function entry, result
  summaries, warnings, errors) so failures can be traced.  Do not write code
  without logging.
- Use `f"{variable = }"` (Python 3.8+ f-string debug syntax) when logging
  variable values, one variable per line:
  ```python
  self.logger.debug(f"{current_chat = }\n{model_info = }")
  ```
- This avoids manual label strings and keeps the variable name in the log output.
- Every Klea CLI defaults to `INFO` console logging (progress on stdout,
  warnings/errors on stderr).  Expose a `--debug` flag and honor the
  `KLEA_LOG_LEVEL` env var via `klea_utils.plogging.resolve_log_level`
  (`--debug` > env var > default `INFO`); `enable_debug_logging()` sets
  the env var so `--debug` propagates to spawned child processes.
  `setup_root_logger` defaults its stderr handler to `INFO`; the
  rotating log file always captures `DEBUG`.  When adding a new CLI,
  wire its `setup_root_logger` call through `resolve_log_level` and add
  the shared `--debug` option.

## DO NOT SPECULATE OR GUESS

When the behavior of code is unclear, **do not propose speculative fixes or guess
at root causes**. Instead:

1. **Read the source** — look at the actual library code (LangGraph, LangChain,
   etc.) to understand how it works.
2. **Write a minimal test** — a 30-line script can confirm or rule out a
   hypothesis in minutes. Do this before proposing multi-file changes.
3. **Use debug logging** — add targeted log statements at key points instead of
   guessing what data looks like.
4. **Collect empirical evidence** — run the test, read the output, then reason
   from evidence.

Speculation wastes time. Every incorrect guess compounds into more guesswork.
If you cannot determine the answer from the source or a test, say so and ask.
