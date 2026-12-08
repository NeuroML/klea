# FastMCP v4 migration (tracked plan)

Status: in progress; P0 (dependency pin) and P2 (tool annotations) landed in 4d7da6de, remaining phases tracked below.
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
| 2 | server constructor | `utils_pkg/klea_utils/mcp/server/bundled.py:35-39` (`FastMCP(...)` construction) | [ ] |
| 3 | CLI run / transport argument | `utils_pkg/klea_utils/mcp/server/bundled.py:77-80` (`mcp.run(transport=...)` entrypoint) | [ ] |
| 4 | tool annotations | `utils_pkg/klea_utils/mcp/registry.py:182-192` (`ToolAnnotations` build in the registration path) | [x] |
| 5 | middleware | `utils_pkg/klea_utils/mcp/registry.py:67-85` (middleware registration / construction) | [ ] |
| 6 | wrapper lifespan and meta access | `utils_pkg/klea_utils/mcp/server/bundled_tools.py:81,161,203,899` (server meta / context attribute access) | [ ] |
| 7 | wrapper lifespan body | `utils_pkg/klea_utils/mcp/server/bundled_tools.py:331-341` (lifespan setup/teardown) | [ ] |
| 8 | lifespan module | `utils_pkg/klea_utils/mcp/lifespan.py:16,39-53` (lifespan generator, context exposure) | [ ] |
| 9 | client construction | `utils_pkg/klea_utils/graph/base.py:27-28` (client imports) | [ ] |
| 10 | client call sites | `utils_pkg/klea_utils/graph/base.py:619,974-1027,1049-1074` (call / result handling) | [ ] |
| 11 | request-id capture | `utils_pkg/klea_utils/mcp/dispatch.py:322-326` (request id capture) | [ ] commit 4440073e: `mode="auto"` decides the protocol era (no kwarg passed to the client); on mcp 2 a tool request is `request.method == "tools/call"`, not a `CallToolRequest` instance; request-id capture is still unverified (`_request_id` missing on `VersionAwareClientSession`). |
| 12 | timeout handling | `utils_pkg/klea_utils/mcp/dispatch.py:103-107` (timeout / deadline read) | [ ] |

## 3. Risks

Risks R1-R8 from the approved migration checklist.

| id | risk | affected file:symbol | mitigation |
| --- | --- | --- | --- |
| R1 | `mcp_config` classes renamed or relocated in v4, so config loading silently falls back to defaults | `bundled.py:35-39`, config loader | import the config class explicitly; assert the resolved server name/transport in a smoke test |
| R2 | `CallToolResult` import path moved, so result parsing raises at import or returns unparsed content | `graph/base.py:27-28,974-1027` | pin the import to the v4 path; add a parse test over a stored payload |
| R3 | request-id capture relies on session-era state that no longer exists in the sessionless (streamable HTTP) model | `dispatch.py:322-326` | capture the id via a context variable set in middleware; keep a fallback when the id is absent |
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
| R3 | **unverified by probe** | The probe did not touch request-id capture. The sessionless caveat stands unchanged: capture the id in middleware via a context variable with an absent-id fallback (guide item 11). |
| R4 | **confirmed, narrowed** | `ToolAnnotations` accepts both spellings, but `model_fields` are `['title', 'read_only_hint', 'destructive_hint', 'idempotent_hint', 'open_world_hint']`, and reading `.readOnlyHint` emits `FastMCPDeprecationWarning: ... MCP SDK v2 renamed this field to read_only_hint`. Construct with the snake_case field names and assert the hints survive registration; camelCase *reads* still work through the deprecation shim. |
| R5 | **partially rejected** | `Context.lifespan_context` is present (`hasattr=True`, `'lifespan_context' in dir(Context)`), so no new accessor is needed. Guide items 6-8 reduce to proving the startup state is non-`None`, not to finding a v4 replacement accessor. |
| R6 | **unverified by probe** | The probe did not exercise `mcp.run(transport=...)`. The P1 CLI dry-start / `--help` test remains required to pin the v4 transport literal. |
| R7 | **rejected** | All touched exports import on 4.2.7: `from fastmcp import FastMCP, Client, Context`; `from fastmcp.tools import Tool, ToolResult`; `from fastmcp.server.lifespan import lifespan`; `from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext`. Caveat: the probe covered `fastmcp.server.lifespan`, not a top-level `fastmcp.lifespan`; use the `fastmcp.server.lifespan` path. |
| R8 | **confirmed** | The four versions resolve together as pinned above, so guide item 1 lands without a floor conflict; pin all four in one edit. |

Additional probe facts for the unprobed items: `Client.__init__` now carries
`mode`, `prior_discover`, `input_required_max_rounds`, `cache`, `extensions`
and `result_claims` alongside `transport`, `timeout` and `auto_initialize`, so
the P4 client construction must not pass a removed kwarg. Guide items 3
(`run(transport=...)`), 11 (request id) and 12 (timeout) remain open.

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
| P5 | request-id capture and timeout handling | `uv run pytest tests -k "dispatch or request_id or timeout"` commit 4440073e: `mode="auto"` decides the protocol era (no kwarg passed to the client); on mcp 2 a tool request is `request.method == "tools/call"`, not a `CallToolRequest` instance; request-id capture is still unverified (`_request_id` missing on `VersionAwareClientSession`). |
| P6 | import cleanup and full suite | `uv run pytest` |

## 5. Progress

Tick the status column as work lands; fill the commit column with the
short SHA of the phase commit.

| phase | status | commit |
| --- | --- | --- |
| P0 | done | `4d7da6de` |
| P1 | pending | - |
| P2 | done | `4d7da6de` |
| P3 | pending | - |
| P4 | pending | - |
| P5 | partial: the `.root` probe is replaced by `request.method == "tools/call"`, but request-id capture still fails with "AttributeError: VersionAwareClientSession object has no attribute _request_id"` and needs the middleware/`_request_id` replacement | commit 4440073e |
| P6 | pending | - |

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
| `utils_pkg/klea_utils/graph/base.py:693` | `t.inputSchema` onto `ToolInfo` |
| `utils_pkg/klea_utils/tools.py:309` | `_format_tool_parameters(t.inputSchema)` |
| `utils_pkg/klea_utils/nodes/tools_caller.py:703` | `block.mimeType` (ImageContent / AudioContent) |
| `utils_pkg/klea_utils/nodes/tools_caller.py:707` | `resource.mimeType` (EmbeddedResource) |
| `utils_pkg/klea_utils/nodes/tools_caller.py:715,717` | `block.mimeType` (ResourceLink) |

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

## 7. Planned edits now known to be unnecessary or narrowed

| guide item / risk | pre-probe plan | after the probe |
| --- | --- | --- |
| item 9, R2 | re-point the `CallToolResult` import to a new v4 path | **drop**: `fastmcp.client.client.CallToolResult` is the v4 path |
| item 6-8, R5 | find the v4 lifespan-context accessor | **narrow**: `Context.lifespan_context` exists; only assert a non-`None` startup state |
| item 2, R1 | re-import relocated `mcp_config` classes | **narrow**: `fastmcp.mcp_config` is intact; only check the `FastMCP(...)` kwargs |
| P6 import cleanup, R7 | bulk import rewrite | **narrow**: verified exports import as-is; only rewrite a `fastmcp.lifespan` reference if one exists (the probe covered `fastmcp.server.lifespan`) |
| item 4, R4 | assume the field spelling changed and hints were dropped | **reverse**: spelling accepted, but reading `.readOnlyHint` is deprecated; prefer `read_only_hint` on new code |
| item 3, item 11, item 12 | assumed covered by the probe | **still open**: transport literal, request id and timeout handling were not exercised |
