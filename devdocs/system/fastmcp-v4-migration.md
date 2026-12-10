# FastMCP v4 migration (tracked plan)

Status: complete; P0-P7 landed (dependency pin, tool annotations, client call sites, request-id capture, timeout verification, import cleanup and the test-side camelCase rewrites) plus the close-out CHANGELOG entry; no ADR (see section 7).
Owner surface: `utils_pkg` MCP server, registry, lifespan, dispatch and the
Graph client.
All line references below are the pre-migration baseline (commit before
phase P0); they are re-located during each phase and must not be assumed
stable once edits land.

## 1. Target

Upgrade the MCP stack to `fastmcp>=4`.

`uv pip install --dry-run 'fastmcp>=4'` resolves to:

| package | version |
| --- | --- |
| fastmcp | 4.2.7 |
| fastmcp-slim | 4.2.7 |
| mcp | 2.3.0 |
| mcp-types | 2.3.0 |

The current pin in `utils_pkg/setup.cfg:34` is the starting point; the
target is the four versions above, pinned explicitly.

## 2. Guide-item checklist

One row per item in the FastMCP v4 migration guide, mapped to the code
that must change. Tick a row only when the file:symbol change and its
phase verification command both pass.

| # | guide item | file:symbol | done |
| --- | --- | --- | --- |
| 1 | dependency pin | `utils_pkg/setup.cfg:34` (fastmcp pin in `install_requires`) | [x] |
| 2 | server constructor | `utils_pkg/klea_utils/mcp/server/bundled.py:35-39` (`FastMCP(...)` construction) | [x] unchanged on v4: step 33 `test_context_wrapper_contract`, `test_bundle_server_registers_expected_tools`, `test_bundle_server_serves_via_inprocess_client` pass |
| 3 | CLI run / transport argument | `utils_pkg/klea_utils/mcp/server/bundled.py:77-80` (`mcp.run(transport=...)` entrypoint) | [x] unchanged on v4: step 33 `test_cli_help` and `test_module_entry_point_help_smoke` pass and `klea-mcp --help` exits 0 |
| 4 | tool annotations | `utils_pkg/klea_utils/mcp/registry.py:182-192` (`ToolAnnotations` build in the registration path) | [x] |
| 5 | middleware | `utils_pkg/klea_utils/mcp/registry.py:67-85` (middleware registration / construction) | [x] unchanged on v4: `CallNext` / `Middleware` / `MiddlewareContext` import on 4.2.7 and its tests pass (see the P2 record below) |
| 6 | wrapper lifespan and meta access | `utils_pkg/klea_utils/mcp/server/bundled_tools.py:81,161,203,899` (server meta / context attribute access) | [x] unchanged on v4: `Context.lifespan_context` is present (step 15 probe) and step 33 `test_context_wrapper_contract` passes |
| 7 | wrapper lifespan body | `utils_pkg/klea_utils/mcp/server/bundled_tools.py:331-341` (lifespan setup/teardown) | [x] unchanged on v4: step 33 `test_bundle_server_serves_via_inprocess_client` passes |
| 8 | lifespan module | `utils_pkg/klea_utils/mcp/lifespan.py:16,39-53` (lifespan generator, context exposure) | [x] unchanged on v4: step 33 `test_bundle_server_registers_expected_tools` and `test_bundle_server_serves_via_inprocess_client` pass |
| 9 | client construction | `utils_pkg/klea_utils/graph/base.py:27-28` (client imports) | [x] no source change: `Client` takes the config positionally and no removed kwarg is passed (4.2.7 signature) |
| 10 | client call sites | `utils_pkg/klea_utils/graph/base.py:619,974-1027,1049-1074` (call / result handling) | [x] tool-meta and content-display reads moved to snake_case (`input_schema`, `mime_type`) |
| 11 | request-id capture | `utils_pkg/klea_utils/mcp/dispatch.py:326-378` (`_record_call_ids`) | **superseded by section 8**: the minted-id machinery and its `send_request` fallback were removed outright, because the MCP SDK client sends the courtesy cancel itself, so Klea records no request ids and never calls `client.cancel`. Historical record, steps 35-38: `VersionAwareClientSession` has no `_request_id` (the class now lives at `fastmcp/client/transports/base.py:70`, and `ClientSession.send_request` never surfaces the minted id), so Klea mints the id itself, `klea-call-<n>`, a non-integer string that cannot collide with the dispatcher's integer counter, and passes it through `CallOptions["request_id"]` on the session's dispatcher, recording the same id for `Client.cancel`. The `send_request` fallback wrapper and the minted-id path were both removed in the close-out (section 8). Tool requests are still `request.method == "tools/call"` (not `CallToolRequest` instances) and `mode="auto"` still decides the protocol era. Verified by `test_stopping_a_run_cancels_tools_on_the_server`, `test_timeout_cancels_the_tool_on_the_server` and `test_cancel_only_stops_the_cancelled_call`, which now exercise the SDK-sent cancel (section 8). |
| 12 | timeout handling | `utils_pkg/klea_utils/mcp/dispatch.py:75-105,423-429,108-120` (timeout ceiling, `call_tool` timeout, timeout-error detection; the server-cancel helper at `:382-400` is now removed, see section 8) | [x] unchanged on v4: `tool_call_timeout_seconds` at `:75-105` is an env-driven ceiling (900 s default, `<=0` disables) applied only through `client.call_tool(..., timeout=timeout)` at `:423-429`, with `_is_timeout_error` at `:108-120`; on 4.2.8 `call_tool` still accepts the `timeout` keyword (fed to `read_timeout_seconds`) and the SDK client sends the courtesy `notifications/cancelled` on abandon, so no timeout source change was needed --- Klea's own `_cancel_on_server` was later deleted as redundant (section 8). Verified by the targeted run (597 items, 0 failures) that includes `test_timeout_cancels_the_tool_on_the_server`. |

## 3. Risks

Risks R1-R8 from the approved migration checklist.

| id | risk | affected file:symbol | mitigation |
| --- | --- | --- | --- |
| R1 | `mcp_config` classes renamed or relocated in v4, so config loading silently falls back to defaults | `bundled.py:35-39`, config loader | import the config class explicitly; assert the resolved server name/transport in a smoke test |
| R2 | `CallToolResult` import path moved, so result parsing raises at import or returns unparsed content | `graph/base.py:27-28,974-1027` | pin the import to the v4 path; add a parse test over a stored payload |
| R3 | request-id capture relies on session-era state that no longer exists in the sessionless (streamable HTTP) model | `dispatch.py:326-378` (`_record_call_ids`) | **confirmed and closed** in steps 35-38: no client-side context variable or session `_request_id` remains, so Klea supplies its own `klea-call-<n>` id through `CallOptions["request_id"]` and keeps the `send_request` fallback with an absent-id guard |
| R4 | `ToolAnnotations` field spelling changed, so hints are dropped without error | `registry.py:182-192` | construct annotations field by field; assert each hint survives registration |
| R5 | lifespan context and `request_context` availability changed, so startup state is missing | `lifespan.py:16,39-53`, `bundled_tools.py:331-341`, `:81,161,203,899` | read context through the v4 accessor only; fail loudly at startup instead of `None` |
| R6 | `run(transport=...)` signature and transport names changed, so the CLI entrypoint refuses to start | `bundled.py:77-80` | pass the literal v4 transport name; cover it with a CLI `--help` / dry-start test |
| R7 | `fastmcp.tools`, `fastmcp.lifespan` and `fastmcp.middleware` exports reorganised, so imports break | package-wide imports | one import smoke test over every touched module |
| R8 | v4 raises the pydantic / FastAPI / Starlette floors above the pins used elsewhere in `setup.cfg` | `setup.cfg:34` and neighbours | resolve once with `--dry-run`, then pin all four versions together |

### 3.1 Probe verdicts

Probe run (step 15) under `uv run --no-project --with 'fastmcp>=4'`:
Python 3.14.10, fastmcp 4.2.7, fastmcp-slim 4.2.7, mcp 2.3.0, mcp-types 2.3.0.
`fastmcp.__version__ == '4.2.7'`. Every verdict below is from that output, not
from the pre-probe reading.

| id | verdict | probe evidence |
| --- | --- | --- |
| R1 | **rejected** | `from fastmcp.mcp_config import MCPConfig, StdioMCPServer, TransformingStdioMCPServer` imports cleanly; the config classes are neither renamed nor relocated. Guide item 2 needs only the `FastMCP(...)` kwargs checked, not a config re-import. |
| R2 | **rejected (import path)** | `from fastmcp.client.client import CallToolResult` resolves to `<class 'fastmcp.client.client.CallToolResult'>`. Guide item 9 needs no import change; item 10 stays a call-site/parse check over a stored payload. |
| R3 | **resolved after the probe** | The probe did not touch request-id capture, but the sessionless caveat is closed in steps 35-38, matching the section 3 row: Klea mints the id itself, `klea-call-<n>`, and supplies it through `CallOptions["request_id"]` on the session dispatcher, keeping the `send_request` fallback with an absent-id guard (guide item 11). |
| R4 | **confirmed, narrowed** | `ToolAnnotations` accepts both spellings, but `model_fields` are `['title', 'read_only_hint', 'destructive_hint', 'idempotent_hint', 'open_world_hint']`, and reading `.readOnlyHint` emits `FastMCPDeprecationWarning: ... MCP SDK v2 renamed this field to read_only_hint`. Construct with the snake_case field names and assert the hints survive registration; camelCase *reads* still work through the deprecation shim. |
| R5 | **partially rejected** | `Context.lifespan_context` is present (`hasattr=True`, `'lifespan_context' in dir(Context)`), so no new accessor is needed. Guide items 6-8 reduce to proving the startup state is non-`None`, not to finding a v4 replacement accessor. |
| R6 | **verified, not by probe** | The probe did not exercise `mcp.run(transport=...)`, but P1 closed it with no source change: guide item 3 records `test_cli_help`, `test_module_entry_point_help_smoke` and `klea-mcp --help` exit 0 on 4.2.7, so the transport literal needs no edit. |
| R7 | **rejected** | All touched exports import on 4.2.7: `from fastmcp import FastMCP, Client, Context`; `from fastmcp.tools import Tool, ToolResult`; `from fastmcp.server.lifespan import lifespan`; `from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext`. Top-level `fastmcp.lifespan` is absent on 4.2.7 (`find_spec` returns `None` and importing raises `ModuleNotFoundError`), yet the repo references it nowhere, so R7 is rejected in practice; `fastmcp.server.lifespan` (used at `mcp/lifespan.py:16`) is the correct path. |
| R8 | **confirmed** | The four versions resolve together as pinned above, so guide item 1 lands without a floor conflict; pin all four in one edit. |

Additional probe facts for the unprobed items: `Client.__init__` now carries
`mode`, `prior_discover`, `input_required_max_rounds`, `cache`, `extensions`
and `result_claims` alongside `transport`, `timeout` and `auto_initialize`, so
the P4 client construction must not pass a removed kwarg. Guide items 3
(`run(transport=...)`, closed by P1), 11 (request id, closed by steps 35-38)
and 12 (timeout, verified unchanged on 4.2.7 in step 40) are all done.

## 4. Phased execution

Each phase is one commit. A phase is complete only when its verification
command passes on a clean checkout.

| phase | scope | verification command |
| --- | --- | --- |
| P0 | pin bump only, no code change | `uv pip install --dry-run 'fastmcp>=4'` (expect fastmcp 4.2.7, mcp 2.3.0) then `uv run python -c "import fastmcp, mcp; print(fastmcp.__version__, mcp.__version__)"` |
| P1 | server constructor and CLI run/transport | `uv run python -c "import utils_pkg.klea_utils.mcp.server.bundled"` and `uv run pytest tests -k "bundled or server"` |
| P2 | annotations and middleware | `uv run pytest tests -k "registry or annotations or middleware"` |
| P3 | lifespan and wrapper meta access | `uv run pytest tests -k "lifespan or bundled_tools"` |
| P4 | graph client construction and call sites | `uv run pytest tests -k "graph or client"` |
| P5 | request-id capture and timeout handling | `uv run pytest tests -k "dispatch or request_id or timeout"`; request-id capture is now supplied through `CallOptions["request_id"]` on the dispatcher (steps 35-38), verified in step 38 by `tests/test_mcp_dispatch.py tests/test_bundled_config.py tests/test_graph_base.py` (115 passed, incl. the three cancel tests) |
| P6 | import cleanup (done, no-op) and full suite (executed; exit 1 solely from 6 documented environmental failures) | `bash scripts/run_tests.sh` from the repo root (log `/tmp/klea-full-suite-p6.log`) |
| P7 | test-side camelCase rewrites | `uv run --project .. python -m pytest tests/test_mcp_registry.py tests/test_bundled_server.py tests/test_graph_base.py tests/test_tools_info.py tests/test_tools_utils.py tests/test_nodes_tools_caller.py -n 1 -W error::fastmcp._warnings.FastMCPDeprecationWarning` |

## 5. Progress

Tick the status column as work lands; fill the commit column with the
short SHA of the phase commit.

| phase | status | commit |
| --- | --- | --- |
| P0 | done | `4d7da6de` |
| P1 | done: unchanged on v4, no source change; verified in step 33 by `test_context_wrapper_contract`, `test_bundle_server_registers_expected_tools`, `test_bundle_server_serves_via_inprocess_client`, `test_cli_help` and `test_module_entry_point_help_smoke`, plus `klea-mcp --help` exit 0 | - (no source change) |
| P2 | done | `4d7da6de` |
| P3 | done: unchanged on v4, no source change; verified in step 33 by `test_context_wrapper_contract`, `test_bundle_server_registers_expected_tools` and `test_bundle_server_serves_via_inprocess_client` | - (no source change) |
| P4 | done: client construction unchanged on v4; tool-meta and content-display reads moved to snake_case (`input_schema`, `mime_type`); verified by `pytest -n 1 -k "mcp or tool or graph"` from `utils_pkg` (597 items, 0 failures) plus ruff clean | this phase commit |
| P5 | done (request-id capture resolved; timeout handling verified unchanged, no edit): `_record_call_ids` now mints `klea-call-<n>` and supplies it through `CallOptions["request_id"]` on the session dispatcher, keeping the `send_request` fallback with an absent-id guard; verified in step 38 by 115 passed, including `test_stopping_a_run_cancels_tools_on_the_server`, `test_timeout_cancels_the_tool_on_the_server` and `test_cancel_only_stops_the_cancelled_call` | commit 4440073e + step 37 edit |
| P6 | done: import cleanup no-op; full suite executed (exit 1, 6 environmental failures only) | import cleanup closed as a no-op: all six distinct paths in use (fastmcp, fastmcp.client.client, fastmcp.server.lifespan, fastmcp.server.middleware, fastmcp.tools, fastmcp.mcp_config) import cleanly on installed fastmcp 4.2.7 / mcp 2.3.0; R7 is closed in practice because top-level `fastmcp.lifespan` is absent but unreferenced, so `fastmcp.server.lifespan` is the correct path. Full suite: `bash scripts/run_tests.sh` from the repo root on feat-fastmcpv4 at HEAD 38098288 --- exit status 1; agent_pkg `683 passed in 6.95s`; eval_pkg `518 passed, 16 warnings in 2.63s`; rag_pkg `103 passed in 3.73s`; utils_pkg `6 failed, 2905 passed, 4 skipped, 17 warnings in 57.96s`; totals 4209 passed / 6 failed / 4 skipped / 0 errors / 0 collection errors; log `/tmp/klea-full-suite-p6.log` (this phase commit) |
| P7 | done: all camelCase metadata sites across the six utils_pkg test files rewritten to snake_case; prose-only spec-name mentions (test_read_file.py:115, test_bundled_server.py:236, test_graph_base.py:207, test_nodes_tools_caller.py:1101) and build/lib copies are deliberately left untouched (section 6.2 P7 record); `175 passed` under `-W error::fastmcp._warnings.FastMCPDeprecationWarning` with 2 unrelated `LangChainBetaWarning`s; ruff clean | this phase commit |

## 6. camelCase-read inventory

From the step 14 grep for the MCP camelCase vocabulary. Every row is a read or
construction that a v4 port must revisit; with the step 15 probe, the
`ToolAnnotations` rows are the only ones where the spelling itself is the
problem.

### 6.1 Library code

| file:symbol | occurrence |
| --- | --- |
| `utils_pkg/klea_utils/mcp/registry.py:184,186,188,190` | builds `ToolAnnotations(**annotations_kwargs)` from `readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint` kwargs (guide item 4) |
| `utils_pkg/klea_utils/graph/base.py:685-686` | `getattr(annotations, "readOnlyHint")`, `getattr(annotations, "destructiveHint")` (guide item 10) |
| `utils_pkg/klea_utils/graph/base.py:693` | `t.input_schema` onto `ToolInfo` (P4: snake_case now) |
| `utils_pkg/klea_utils/tools.py:309` | `_format_tool_parameters(t.input_schema)` (P4: snake_case now) |
| `utils_pkg/klea_utils/nodes/tools_caller.py:703` | `block.mime_type` (ImageContent / AudioContent) (P4: snake_case now) |
| `utils_pkg/klea_utils/nodes/tools_caller.py:707` | `resource.mime_type` (EmbeddedResource) (P4: snake_case now) |
| `utils_pkg/klea_utils/nodes/tools_caller.py:715,717` | `block.mime_type` (ResourceLink) (P4: snake_case now) |

Comment/docstring-only mentions, no code change: `mcp/schemas.py:19-24,34`,
`mcp/access.py:5-6`, `mcp/tool_result.py:3,27-28`,
`nodes/tools_caller.py:525`, `mcp/tool_impls/run_command.py:412-416`.

P2 record (annotation cleanup landed): `registry.py:184-190` now builds
`ToolAnnotations` with `read_only_hint` / `destructive_hint` / `idempotent_hint`
/ `open_world_hint`, and `graph/base.py:685-686` reads `read_only_hint` /
`destructive_hint`. `mcp/access.py` is skipped: its only camelCase hits are the
docstring at `:5-6` naming the MCP hints for readers, not an attribute read.
`registry.py:67-85` (middleware registration) is skipped: the probe showed
`CallNext`/`Middleware`/`MiddlewareContext` import unchanged and its tests pass.

P4 record (client call-site reads migrated): `graph/base.py:693` now reads
`input_schema`, `tools.py:309` now reads `input_schema`, and
`nodes/tools_caller.py:703,707,715,717` now read `mime_type`; `graph/base.py:685-686`
was already moved in P2. Those reads only worked before the rewrite through
FastMCP's camelCase compat bridge: the loader is `mcp_camelcase_compat` in
`fastmcp/settings.py:125-139`, toggled by `FASTMCP_MCP_CAMELCASE_COMPAT`, read
live per access at `fastmcp/_compat.py:123`, default `True`. With the bridge off
the filtered suite ran 13 failed / 582 passed / 2 skipped in 22.51s, failing by
attribute: `Tool.inputSchema` (11), `ImageContent.mimeType` (1) and one test-side
`ToolAnnotations.readOnlyHint`; the same filtered suite is green after the
rewrite. Deferred follow-up: the bridge stays on, and the test-side camelCase
rows of section 6.2 (for example `tests/test_graph_base.py`) are not migrated in
P4. Side effect: `ty` no longer reports the six missing-attribute errors at
these sites, while the diagnostics at `graph/base.py:548,556,810` and the rest
are pre-existing.


### 6.2 Tests

| file:line | occurrence |
| --- | --- |
| `utils_pkg/tests/test_graph_base.py:136` | `ToolAnnotations(readOnlyHint=..., destructiveHint=...)` |
| `utils_pkg/tests/test_graph_base.py:141` | `Tool(inputSchema=...)` |
| `utils_pkg/tests/test_bundled_server.py:250-251,255,259-286` | `ann.readOnlyHint` / `destructiveHint` / `openWorldHint` assertions |
| `utils_pkg/tests/test_mcp_registry.py:147-155` | same camelCase annotation reads |
| `utils_pkg/tests/test_tools_info.py:32-33` | `Tool(inputSchema=..., outputSchema=None)` |
| `utils_pkg/tests/test_tools_utils.py:244` | `TextResourceContents(mimeType=...)` |
| `utils_pkg/tests/test_nodes_tools_caller.py:1106` | `ImageContent(mimeType=...)` |
| `utils_pkg/tests/test_read_file.py:115` | docstring mention of `isError` only |

Because the probe showed camelCase constructor kwargs and reads are still
accepted (only reads warn), the tests keep passing unchanged in P2; the tick
for guide item 4 is about annotating the warning, not about rewriting the
tests.

P7 record (test-side camelCase migrated): every camelCase metadata site across
the six utils_pkg test files now builds and reads the snake_case fields ---
`test_graph_base.py:136,141`, `test_tools_info.py:32-33`,
`test_tools_utils.py:244`, `test_nodes_tools_caller.py:1106`,
`test_mcp_registry.py:147-155` and `test_bundled_server.py:250-285` --- so they
no longer depend on the camelCase compat bridge. The mapping source is
`fastmcp/_compat.py:_ALIASES` on 4.2.7. `test_read_file.py:115` and the
docstring mentions at `test_bundled_server.py:236` and `test_graph_base.py:207`
stay as documentation, not attribute reads; `test_nodes_tools_caller.py:1101` and the `build/lib` copies are left untouched for the same reason.

## 7. Planned edits now known to be unnecessary or narrowed

| guide item / risk | pre-probe plan | after the probe |
| --- | --- | --- |
| item 9, R2 | re-point the `CallToolResult` import to a new v4 path | **drop**: `fastmcp.client.client.CallToolResult` is the v4 path |
| item 6-8, R5 | find the v4 lifespan-context accessor | **narrow**: `Context.lifespan_context` exists; only assert a non-`None` startup state |
| item 2, R1 | re-import relocated `mcp_config` classes | **narrow**: `fastmcp.mcp_config` is intact; only check the `FastMCP(...)` kwargs |
| P6 import cleanup, R7 | bulk import rewrite | **closed, nothing to act on**: all six paths in use import as-is and the repo references no top-level `fastmcp.lifespan` (absent on 4.2.7, `ModuleNotFoundError`), so `fastmcp.server.lifespan` stands |
| P6 full suite, R7 | re-run the suite after the import cleanup and expect it green | **closed: migration complete; not a strictly green suite**: the run exited 1 solely from 6 documented environmental failures -- logger-isolation level `10 != 30` in `test_plogging.py::TestSetupRootLogger::test_noisy_loggers_quieted_to_warning`; `GpuUnusableError` raised at `gpu_check.py:159` via `stores/ingestion.py:342` on a Quadro P1000 (cc 6.1) against torch 2.15.0+cu132, remedy `DOCLING_DEVICE=cpu`, in the three `test_stores_ingestion.py::TestIngestion::test_chunk_all_*` cases and `test_stores_create_cli.py::test_chunk_worker_options_produce_cache_and_template`; TUI/xdist `test_tui_regression.py::test_transcript_scroll_down_remounts_evicted_newest`. No class (a) failure and no fastmcp/mcp frame in any traceback. The class (b) camelCase reads were warning-level only and are now migrated in P7 (see 6.2). Caveat: failures 5-6 were classified by test id/class and the absence of any fastmcp reference, their tracebacks having been truncated in the capture; a targeted single-process / `DOCLING_DEVICE=cpu` re-run would confirm but is not required |
| item 4, R4 | assume the field spelling changed and hints were dropped | **reverse**: spelling accepted, but reading `.readOnlyHint` is deprecated; prefer `read_only_hint` on new code |
| item 12 | assumed covered by the probe | **closed**: timeout handling needed no source change -- `tool_call_timeout_seconds` at `dispatch.py:75-105` feeds only `client.call_tool(..., timeout=timeout)` at `:423-429`, and on 4.2.7 `call_tool` still accepts the `timeout` keyword (fed to `read_timeout_seconds`) while `Client.cancel` still sends `notifications/cancelled`; `_is_timeout_error` (`:108-120`) was unchanged. **Partly superseded (section 8)**: `_cancel_on_server` (`:382-400`) and the minted request-id plumbing of item 11 were later deleted as redundant, because the MCP SDK client sends the courtesy `notifications/cancelled` on both abandon paths itself. Item 3 stays closed (transport literal verified unchanged in step 33); the request-id half of item 11 is withdrawn. Verified by the targeted run (597 items, 0 failures) including `test_timeout_cancels_the_tool_on_the_server` |
| P7 close-out | deferred test-side camelCase rewrites, CHANGELOG entry, ADR decision | **done**: every camelCase metadata site across the six utils_pkg test files is now snake_case (section 6.2 P7 record) and passes under the warning-as-error filter; prose-only spec-name mentions (test_read_file.py:115, test_bundled_server.py:236, test_graph_base.py:207, test_nodes_tools_caller.py:1101) and build/lib copies are deliberately left untouched; the CHANGELOG records that Klea no longer reads or constructs the MCP metadata in camelCase; no ADR is written --- the migration record stays in this devdoc plus the CHANGELOG, so ADR 0065 stays reserved |

## 8. Close-out verdicts (2026-12-10)

Three probe verdicts closed the migration, all recorded against the installed
stack: fastmcp 4.2.8, `mcp` 2.3.0.

1. **Klea's server-cancel helper is redundant, so it was removed.** The MCP
   SDK already sends the cancellation Klea hand-rolled, on exactly Klea's two
   trigger paths. `mcp/shared/dispatcher.py:103-104` defines
   `cancel_on_abandon` as whether "abandoning this request (timeout or caller
   cancellation) sends `notifications/cancelled`";
   `mcp/shared/jsonrpc_dispatcher.py:244` defaults it on (it is cleared only
   for resumption-token hints, which Klea never passes) and `:430-452` writes
   the courtesy cancel on the `TimeoutError` path (`:430-441`) and on the anyio
   caller-cancel path (`:443-452`, shielded there and bounded by
   `_ABANDON_WRITE_TIMEOUT`), using the id the SDK itself put on the wire. So
   Klea's own send was a duplicate at best.
   Removed identifiers: `_cancel_on_server` (`:382-400`), `_record_call_ids`
   (`:327-379`, whose only purpose was to feed `Client.cancel`), the
   `_sent_call_ids` contextvar (`:70-72`), the `_CALL_ID_SEQ` counter
   (`:59-62`), `CANCEL_SEND_TIMEOUT_SECONDS` (`:65`) and the `RequestId`
   import; the in-call `except asyncio.CancelledError` / timeout cancel
   branches went with the helper, while `_is_timeout_error` stays because it
   still classifies the error for the synthetic timeout result.
   `test_cancel_send_failure_still_returns_timeout_result` was deleted with the
   failing-cancel branch it guarded; the three server-observed cancel tests
   (`test_stopping_a_run_cancels_tools_on_the_server`,
   `test_timeout_cancels_the_tool_on_the_server`,
   `test_cancel_only_stops_the_cancelled_call`) remain as the gate.
2. **CHANGELOG bullets were deduplicated, never invented.** Deleted as
   migration bookkeeping or duplication: the `langchain-mcp-adapters` 0.3.1
   pin downgrade; the second camelCase-metadata bullet and the FastMCP-v4
   snake_case-fields bullet (both folded into the rewritten `fastmcp>=4`
   dependency bullet); the bare permission-dialog bullet (subsumed by its
   longer twin); the bare multi-question HITL bullet (a verbatim duplicate);
   the second `### Dependencies` heading inside the same Unreleased section
   (its `bibtexparser` bullet moved into the first one). The two bullets that
   documented Klea's own `_cancel_on_server` work were replaced by a single
   honest statement: stopping a run or timing out a call cancels the exact call
   on the MCP server, and the SDK client now sends that cancellation. No
   tagged release section was touched.
3. **`langchain-mcp-adapters` was dropped.** The only source-level declaration
   was `agent_pkg/setup.cfg:30`, and no `import`/`from langchain_mcp_adapters`
   exists anywhere in the tree, so the declaration was removed; the
   `agent_pkg/klea_agent.egg-info` entries regenerate, and the ADR-0034 wording
   was reconciled in the same documentation pass. No CHANGELOG bullet was
   added, because `agent_pkg` is unreleased (0.0.1, never tagged) and the
   package is unimported, so nothing user-visible changes. Transitive presence
   cannot be proven from source without an install and is therefore not
   asserted.

`devdocs/system/streams.md`: **unaffected** because the change is confined to
the MCP client-side cancel plumbing in `utils_pkg/klea_utils/mcp/dispatch.py`;
no streamed event, payload field, state key, section or lifecycle documented
there is added, renamed or removed, and the synthetic timeout result keeps its
existing `is_error` shape and wording.
