#!/usr/bin/env python3
"""
Tests for client-side MCP tool-call dispatch with permission gating.

File: utils_pkg/tests/test_mcp_dispatch.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import logging
import os

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.client import CallToolResult
from klea_utils.client_context import ClientContext
from klea_utils.mcp.dispatch import (
    DEFAULT_TOOL_CALL_TIMEOUT_SECONDS,
    TOOL_CALL_TIMEOUT_ENV_VAR,
    dispatch_tool_calls,
    resource_key,
    tool_call_timeout_seconds,
)
from klea_utils.mcp.permission_hitl import PermissionResolution
from klea_utils.mcp.schemas import ToolCallSchema, ToolInfo
from mcp.types import TextContent


class FakeMCPClient:
    """Minimal MCP client fake recording calls made to it."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.timeouts: list[float | None] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def call_tool(self, name, arguments, raise_on_error=False, timeout=None):
        self.calls.append((name, arguments))
        self.timeouts.append(timeout)
        return CallToolResult(content=[], structured_content=None, meta=None)


async def test_dispatch_empty_input():
    client = FakeMCPClient()
    results = await dispatch_tool_calls(client, [])
    assert results == []
    assert client.calls == []


class FakeSessionPool:
    """Minimal pool fake returning one client per session id."""

    def __init__(self, client: FakeMCPClient):
        self.client = client
        self.requested: list[str] = []
        self.contexts: list[ClientContext | None] = []

    async def get(
        self, session_id: str, client_context: ClientContext | None = None
    ) -> FakeMCPClient:
        self.requested.append(session_id)
        self.contexts.append(client_context)
        return self.client


async def test_dispatch_uses_pooled_session_client():
    """A session id + pool selects the pooled client, not the shared one."""
    shared = FakeMCPClient()
    pooled = FakeMCPClient()
    pool = FakeSessionPool(pooled)

    results = await dispatch_tool_calls(
        shared,
        [("a", {"x": 1})],
        session_id="thread-1",
        mcp_session_pool=pool,
    )

    assert [r.is_error for r in results] == [False]
    assert pool.requested == ["thread-1"]
    assert pool.contexts == [None]
    assert pooled.calls == [("a", {"x": 1})]
    assert shared.calls == []


async def test_dispatch_forwards_client_context_to_pool():
    """The client context is forwarded with the session id."""
    shared = FakeMCPClient()
    pooled = FakeMCPClient()
    pool = FakeSessionPool(pooled)
    context = ClientContext(cwd="/tmp/project", env={"A": "1"})

    await dispatch_tool_calls(
        shared,
        [("a", {"x": 1})],
        session_id="thread-1",
        mcp_session_pool=pool,
        client_context=context,
    )

    assert pool.contexts == [context]
    assert pooled.calls == [("a", {"x": 1})]


async def test_dispatch_calls_all_tools_in_order():
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("a", {"x": 1}), ("b", {"y": 2})],
    )
    assert [r.is_error for r in results] == [False, False]
    assert client.calls == [("a", {"x": 1}), ("b", {"y": 2})]


async def test_dispatch_denies_outside_project_without_calling(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.touch()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}
    results = await dispatch_tool_calls(
        client,
        [("list_files", {"path": str(outside)})],
        tools,
        str(root),
    )

    assert len(results) == 1
    assert results[0].is_error
    assert "denied" in str(results[0].content)
    assert client.calls == []


async def test_dispatch_not_a_path_proceeds(tmp_path):
    """A "not a path" decision lets the call proceed (not a denial)."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}

    def resolver(requests):
        return PermissionResolution(not_a_path=[r.approval_key for r in requests])

    results = await dispatch_tool_calls(
        client,
        [("list_files", {"path": str(outside)})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_dispatch_resolves_relative_path_to_absolute(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    client = FakeMCPClient()
    tools = {"read_file": ToolInfo(checkpaths=["path"])}
    await dispatch_tool_calls(
        client,
        [("read_file", {"path": "a.txt"})],
        tools,
        str(root),
    )
    assert client.calls == [("read_file", {"path": str(root / "a.txt")})]


async def test_dispatch_sets_run_command_working_directory(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    client = FakeMCPClient()
    tools = {"run_command": ToolInfo(checkpaths=["working_directory"])}
    await dispatch_tool_calls(
        client,
        [("run_command", {"command": "pwd"})],
        tools,
        str(root),
    )
    assert client.calls == [
        ("run_command", {"command": "pwd", "working_directory": str(root)})
    ]


async def test_dispatch_heuristic_resolves_third_party_relative_path(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    client = FakeMCPClient()
    # An unannotated third-party tool: no checkpaths, no tags.
    tools = {"ext_read": ToolInfo()}
    await dispatch_tool_calls(
        client,
        [("ext_read", {"path": "notes.txt"})],
        tools,
        str(root),
    )
    assert client.calls == [("ext_read", {"path": str(root / "notes.txt")})]


async def test_dispatch_mixed_keeps_order(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.touch()

    client = FakeMCPClient()
    tools = {
        "list_files": ToolInfo(meta={"checkpaths": ["path"]}),
        "other": ToolInfo(),
    }
    results = await dispatch_tool_calls(
        client,
        [
            ("list_files", {"path": str(root)}),
            ("list_files", {"path": str(outside)}),
            ("other", {"n": 1}),
        ],
        tools,
        str(root),
    )

    assert [r.is_error for r in results] == [False, True, False]
    assert client.calls == [
        ("list_files", {"path": str(root)}),
        ("other", {"n": 1}),
    ]


async def test_dispatch_resolver_allows(tmp_path):
    """A resolver that allows the request lets the call reach the server."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}
    seen: list = []

    def resolver(requests):
        seen.append(requests)
        return PermissionResolution(
            allowed_now=[request.directory for request in requests]
        )

    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("list_files", {"path": str(outside)})]
    assert seen and seen[0][0].directory == str(outside)


async def test_dispatch_resolver_session_approval_allows(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}
    resolver = lambda requests: PermissionResolution(
        allowed_session=[request.directory for request in requests]
    )
    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_dispatch_resolver_denial_blocks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}
    resolver = lambda requests: PermissionResolution(
        denied=[request.directory for request in requests]
    )
    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert results[0].is_error
    assert "denied by the user" in str(results[0].content)
    assert client.calls == []


async def test_dispatch_allowed_dirs_skip_resolver(tmp_path):
    """A session-approved directory needs no resolver and reaches the server."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(meta={"checkpaths": ["path"]})}

    def resolver(requests):  # pragma: no cover - must not be called
        raise AssertionError("resolver called for an approved directory")

    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        tools,
        str(root),
        allowed_dirs=[str(outside)],
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_dispatch_picker_declared_path_triggers_gate(tmp_path):
    """A tool with no checkpaths is still gated on a picker-declared path."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"other": ToolInfo()}
    resolver = lambda requests: PermissionResolution(
        denied=[request.directory for request in requests]
    )
    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="other", args={}, paths=[str(outside)])],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert results[0].is_error
    assert client.calls == []


async def test_dispatch_without_meta_skips_gate(tmp_path):
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("list_files", {"path": str(tmp_path)})],
    )
    assert [r.is_error for r in results] == [False]
    assert client.calls == [("list_files", {"path": str(tmp_path)})]


async def test_dispatch_rejects_unknown_and_empty_names():
    """A hallucinated/empty name is rejected without a server call."""
    client = FakeMCPClient()
    tools = {"read": ToolInfo()}
    results = await dispatch_tool_calls(
        client,
        [("read", {}), ("", {}), ("made_up", {})],
        tools,
    )
    assert [r.is_error for r in results] == [False, True, True]
    assert "Unknown tool" in str(results[1].content)
    assert "Unknown tool" in str(results[2].content)
    assert client.calls == [("read", {})]


async def test_dispatch_empty_name_rejected_without_catalogue():
    """Without a catalogue an empty name is still rejected."""
    client = FakeMCPClient()
    results = await dispatch_tool_calls(client, [("", {}), ("any", {})])
    assert [r.is_error for r in results] == [True, False]
    assert client.calls == [("any", {})]


async def test_dispatch_leading_denied_keeps_order(tmp_path):
    """Leading denied must not shift later results (old insert bug)."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.touch()

    client = FakeMCPClient()
    tools = {
        "list_files": ToolInfo(meta={"checkpaths": ["path"]}),
        "other": ToolInfo(),
    }
    results = await dispatch_tool_calls(
        client,
        [
            ("list_files", {"path": str(outside)}),
            ("list_files", {"path": str(root)}),
            ("other", {"n": 1}),
        ],
        tools,
        str(root),
    )

    assert [r.is_error for r in results] == [True, False, False]
    assert client.calls == [
        ("list_files", {"path": str(root)}),
        ("other", {"n": 1}),
    ]


async def test_dispatch_read_only_denies_destructive():
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("search", {}), ("delete", {})],
        {"search": ToolInfo(read_only=True), "delete": ToolInfo(destructive=True)},
        access_level="read_only",
    )
    assert [r.is_error for r in results] == [False, True]
    assert client.calls == [("search", {})]
    assert "delete" in str(results[1].content)


async def test_dispatch_on_dispatch_gets_only_admitted_calls():
    """``on_dispatch`` names only calls that passed every gate (#259 review)."""
    client = FakeMCPClient()
    seen: list[list[int]] = []
    await dispatch_tool_calls(
        client,
        [("search", {}), ("delete", {}), ("nope", {}), ("search", {"q": "x"})],
        {"search": ToolInfo(read_only=True), "delete": ToolInfo(destructive=True)},
        access_level="read_only",
        on_dispatch=seen.append,
    )
    assert seen == [[0, 3]]
    assert [name for name, _ in client.calls] == ["search", "search"]


async def test_dispatch_on_dispatch_not_called_when_all_denied():
    seen: list[list[int]] = []
    await dispatch_tool_calls(
        FakeMCPClient(),
        [("delete", {})],
        {"delete": ToolInfo(destructive=True)},
        access_level="read_only",
        on_dispatch=seen.append,
    )
    assert seen == []


async def test_dispatch_full_allows_destructive():
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("delete", {})],
        {"delete": ToolInfo(destructive=True)},
        access_level="full",
    )
    assert [r.is_error for r in results] == [False]
    assert client.calls == [("delete", {})]


async def test_dispatch_read_only_denies_unannotated():
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("plain", {})],
        {"plain": ToolInfo()},
        access_level="read_only",
    )
    assert results[0].is_error
    assert client.calls == []


async def test_dispatch_refuses_tools_of_a_disabled_server():
    """A call to a disabled server's tool is refused before dispatch (#226)."""
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("bundled_read", {}), ("nml_list", {})],
        {
            "bundled_read": ToolInfo(server="bundled"),
            "nml_list": ToolInfo(server="nml"),
        },
        disabled_servers=["nml"],
    )
    assert [r.is_error for r in results] == [False, True]
    assert client.calls == [("bundled_read", {})]
    assert "/mcp enable nml" in str(results[1].content)


async def test_dispatch_disabled_server_gate_runs_with_path_check_off():
    """Path check ``off`` skips the access gate, not the disabled-server gate."""
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client,
        [("nml_list", {})],
        {"nml_list": ToolInfo(server="nml")},
        disabled_servers=["nml"],
        path_check_mode="off",
    )
    assert results[0].is_error
    assert client.calls == []


async def test_dispatch_without_tool_infos_skips_gates():
    """With no tool-info map neither gate runs, even under read_only (compat)."""
    client = FakeMCPClient()
    results = await dispatch_tool_calls(
        client, [("delete", {})], access_level="read_only"
    )
    assert [r.is_error for r in results] == [False]
    assert client.calls == [("delete", {})]


async def test_one_tool_fails_others_succeed():
    class FailingClient(FakeMCPClient):
        async def call_tool(self, name, arguments, raise_on_error=False, timeout=None):
            self.calls.append((name, arguments))
            self.timeouts.append(timeout)
            if name == "bad_tool":
                raise RuntimeError("boom")
            return CallToolResult(content=[], structured_content=None, meta=None)

    client = FailingClient()
    results = await dispatch_tool_calls(
        client,
        [("good", {"x": 1}), ("bad_tool", {"y": 2}), ("good2", {"z": 3})],
    )

    assert len(results) == 3
    assert results[0].is_error is False
    assert results[1].is_error is True
    first = results[1].content[0]
    assert isinstance(first, TextContent)
    assert "RuntimeError" in first.text
    assert "boom" in first.text
    assert results[2].is_error is False
    # All three were attempted; order preserved despite middle failure
    assert client.calls == [
        ("good", {"x": 1}),
        ("bad_tool", {"y": 2}),
        ("good2", {"z": 3}),
    ]


def test_tool_call_timeout_env_override(monkeypatch):
    monkeypatch.setenv(TOOL_CALL_TIMEOUT_ENV_VAR, "42")
    assert tool_call_timeout_seconds() == 42.0


def test_tool_call_timeout_invalid_env_falls_back(monkeypatch, caplog):
    monkeypatch.setenv(TOOL_CALL_TIMEOUT_ENV_VAR, "nope")
    with caplog.at_level(logging.WARNING):
        assert tool_call_timeout_seconds() == DEFAULT_TOOL_CALL_TIMEOUT_SECONDS
    assert TOOL_CALL_TIMEOUT_ENV_VAR in caplog.text


def test_tool_call_timeout_non_finite_falls_back(monkeypatch):
    for raw in ("inf", "nan"):
        monkeypatch.setenv(TOOL_CALL_TIMEOUT_ENV_VAR, raw)
        assert tool_call_timeout_seconds() == DEFAULT_TOOL_CALL_TIMEOUT_SECONDS


def test_tool_call_timeout_can_be_disabled(monkeypatch):
    for raw in ("0", "-1"):
        monkeypatch.setenv(TOOL_CALL_TIMEOUT_ENV_VAR, raw)
        assert tool_call_timeout_seconds() is None


def test_tool_call_timeout_default(monkeypatch):
    monkeypatch.delenv(TOOL_CALL_TIMEOUT_ENV_VAR, raising=False)
    assert tool_call_timeout_seconds() == DEFAULT_TOOL_CALL_TIMEOUT_SECONDS


async def test_dispatch_passes_resolved_timeout(monkeypatch):
    monkeypatch.setenv(TOOL_CALL_TIMEOUT_ENV_VAR, "77")
    client = FakeMCPClient()
    await dispatch_tool_calls(client, [("a", {})])
    assert client.timeouts == [77.0]


async def test_dispatch_call_timeout_override():
    client = FakeMCPClient()
    await dispatch_tool_calls(client, [("a", {})], call_timeout=5.0)
    assert client.timeouts == [5.0]


async def test_dispatch_timeout_disabled_passes_none():
    client = FakeMCPClient()
    await dispatch_tool_calls(client, [("a", {})], call_timeout=0)
    assert client.timeouts == [None]


async def test_dispatch_timeout_becomes_error():
    class TimeoutClient(FakeMCPClient):
        async def call_tool(self, name, arguments, raise_on_error=False, timeout=None):
            self.calls.append((name, arguments))
            self.timeouts.append(timeout)
            raise TimeoutError("timed out")

    client = TimeoutClient()
    results = await dispatch_tool_calls(client, [("slow", {})], call_timeout=3.0)

    assert results[0].is_error is True
    assert "timed out" in str(results[0].content)


def test_resource_key_normalises_checkpath_values():
    infos = {"edit_file": ToolInfo(checkpaths=["path"], destructive=True)}
    call = ToolCallSchema(tool="edit_file", args={"path": "./a/b.txt"})
    assert resource_key(call, infos) == frozenset({os.path.normpath("a/b.txt")})


def test_resource_key_empty_without_identifiable_resource():
    infos = {
        "plain": ToolInfo(),
        "grep": ToolInfo(checkpaths=["path"]),
    }
    assert (
        resource_key(ToolCallSchema(tool="nope", args={"path": "x"}), infos)
        == frozenset()
    )
    assert (
        resource_key(ToolCallSchema(tool="plain", args={"path": "x"}), infos)
        == frozenset()
    )
    # Declared checkpath absent from the arguments.
    assert resource_key(ToolCallSchema(tool="grep", args={}), infos) == frozenset()


def test_resource_key_reads_folded_meta_checkpaths():
    infos = {"edit_file": ToolInfo(meta={"checkpaths": ["path"]})}
    call = ToolCallSchema(tool="edit_file", args={"path": "a.txt"})
    assert resource_key(call, infos) == frozenset({"a.txt"})


def test_resource_key_without_tool_infos():
    assert (
        resource_key(ToolCallSchema(tool="edit_file", args={"path": "a"}), None)
        == frozenset()
    )


def test_resource_key_flags_same_file_across_tools():
    infos = {
        "edit_file": ToolInfo(checkpaths=["path"]),
        "write_file": ToolInfo(checkpaths=["path"]),
    }
    a = resource_key(ToolCallSchema(tool="edit_file", args={"path": "X"}), infos)
    b = resource_key(ToolCallSchema(tool="write_file", args={"path": "./X"}), infos)
    assert a & b == frozenset({"X"})


class _ConcurrencyClient:
    """Fake client tracking concurrent execution per ``path`` resource."""

    def __init__(self):
        self.events: list[str] = []
        self._active: set[str] = set()
        self._active_count = 0
        self.max_active = 0
        self.same_resource_overlap = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def call_tool(self, name, arguments, raise_on_error=False, timeout=None):
        path = arguments.get("path", "")
        if path in self._active:
            self.same_resource_overlap = True
        self._active.add(path)
        self._active_count += 1
        self.max_active = max(self.max_active, self._active_count)
        self.events.append(f"start:{path}")
        await asyncio.sleep(0.01)
        self._active.discard(path)
        self._active_count -= 1
        self.events.append(f"end:{path}")
        return CallToolResult(content=[], structured_content=None, meta=None)


async def test_dispatch_serialises_same_resource_calls(tmp_path):
    client = _ConcurrencyClient()
    infos = {"edit_file": ToolInfo(checkpaths=["path"])}

    await dispatch_tool_calls(
        client,
        [("edit_file", {"path": "X"}), ("edit_file", {"path": "X"})],
        tool_infos=infos,
        project_root=str(tmp_path),
    )

    x = str(tmp_path / "X")
    assert client.same_resource_overlap is False
    assert client.events == [f"start:{x}", f"end:{x}", f"start:{x}", f"end:{x}"]


async def test_dispatch_runs_different_resources_concurrently():
    client = _ConcurrencyClient()
    infos = {"edit_file": ToolInfo(checkpaths=["path"])}

    await dispatch_tool_calls(
        client,
        [("edit_file", {"path": "X"}), ("edit_file", {"path": "Y"})],
        tool_infos=infos,
    )

    assert client.max_active == 2


async def test_dispatch_merges_coverage_for_same_directory(tmp_path):
    """Two calls touching one directory produce one ask listing both files."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    tools = {"list_files": ToolInfo(checkpaths=["path"])}
    seen: list = []

    def resolver(requests):
        seen.append(requests)
        return PermissionResolution(
            allowed_session=[request.approval_key for request in requests]
        )

    await dispatch_tool_calls(
        client,
        [
            ToolCallSchema(tool="list_files", args={"path": str(outside / "a")}),
            ToolCallSchema(tool="list_files", args={"path": str(outside / "b")}),
        ],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert len(seen) == 1
    assert len(seen[0]) == 1
    assert set(seen[0][0].covered_paths) == {
        str(outside / "a"),
        str(outside / "b"),
    }


async def test_dispatch_sensitive_requires_approval(tmp_path):
    """A sensitive file inside the root is prompted (second round)."""
    root = tmp_path / "root"
    root.mkdir()
    (root / ".env").write_text("K=1")

    client = FakeMCPClient()
    tools = {"read_file": ToolInfo(meta={"checkpaths": ["path"]})}
    seen: list = []

    def resolver(requests):
        seen.append(requests)
        return PermissionResolution(
            allowed_session=[request.approval_key for request in requests]
        )

    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="read_file", args={"path": ".env"})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("read_file", {"path": str(root / ".env")})]
    assert seen and seen[0][0].kind == "sensitive"


async def test_dispatch_sensitive_denial_blocks(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / ".env").write_text("K=1")

    client = FakeMCPClient()
    tools = {"read_file": ToolInfo(meta={"checkpaths": ["path"]})}
    resolver = lambda requests: PermissionResolution(
        denied=[request.approval_key for request in requests]
    )
    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="read_file", args={"path": ".env"})],
        tools,
        str(root),
        permission_resolver=resolver,
    )

    assert results[0].is_error
    assert "denied by the user" in str(results[0].content)
    assert client.calls == []


async def test_dispatch_allowed_files_skip_resolver(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    env = root / ".env"
    env.write_text("K=1")

    client = FakeMCPClient()
    tools = {"read_file": ToolInfo(meta={"checkpaths": ["path"]})}

    def resolver(requests):  # pragma: no cover - must not be called
        raise AssertionError("resolver called for an approved sensitive file")

    results = await dispatch_tool_calls(
        client,
        [ToolCallSchema(tool="read_file", args={"path": ".env"})],
        tools,
        str(root),
        allowed_files=[str(env)],
        permission_resolver=resolver,
    )

    assert [r.is_error for r in results] == [False]
    assert client.calls == [("read_file", {"path": str(env)})]


def _slow_server(started: list[str], cancelled: list[str]) -> FastMCP:
    """Server whose ``slow`` tool records when it starts and is cancelled."""
    server = FastMCP("slow-server")

    @server.tool
    async def slow(tag: str, seconds: float = 30.0) -> str:
        started.append(tag)
        try:
            await asyncio.sleep(seconds)
        except asyncio.CancelledError:
            cancelled.append(tag)
            raise
        return tag

    return server


async def _wait_for(predicate, timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_stopping_a_run_cancels_tools_on_the_server():
    """A stopped run asks the server to stop its running tools (issue 254)."""
    started: list[str] = []
    cancelled: list[str] = []
    client = Client(_slow_server(started, cancelled))
    async with client:
        run = asyncio.create_task(
            dispatch_tool_calls(
                client, [("slow", {"tag": "a"}), ("slow", {"tag": "b"})]
            )
        )
        await _wait_for(lambda: len(started) == 2)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        await _wait_for(lambda: sorted(cancelled) == ["a", "b"])

        # The session still works after the cancel.
        results = await dispatch_tool_calls(
            client, [("slow", {"tag": "c", "seconds": 0})]
        )
        assert results[0].is_error is False


async def test_timeout_cancels_the_tool_on_the_server():
    """A timed out call also asks the server to stop the tool."""
    started: list[str] = []
    cancelled: list[str] = []
    client = Client(_slow_server(started, cancelled))
    async with client:
        results = await dispatch_tool_calls(
            client, [("slow", {"tag": "a"})], call_timeout=0.2
        )
        assert results[0].is_error is True
        text = results[0].content[0]
        assert isinstance(text, TextContent)
        assert "timed out" in text.text
        await _wait_for(lambda: cancelled == ["a"])


async def test_cancel_only_stops_the_cancelled_call():
    """Calls in parallel on one client each cancel only their own request."""
    started: list[str] = []
    cancelled: list[str] = []
    client = Client(_slow_server(started, cancelled))
    async with client:
        stopped = asyncio.create_task(
            dispatch_tool_calls(client, [("slow", {"tag": "a"})])
        )
        kept = asyncio.create_task(
            dispatch_tool_calls(client, [("slow", {"tag": "b", "seconds": 0.5})])
        )
        await _wait_for(lambda: len(started) == 2)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopped
        results = await kept
        assert results[0].is_error is False
        assert cancelled == ["a"]


async def test_cancel_send_failure_still_returns_timeout_result():
    """A failing cancel send must not hide the synthetic timeout result.

    Guards the failing-cancel branch of ``_cancel_on_server``: when the
    ``notifications/cancelled`` send itself raises (it is best effort, only
    logged), the caller must still receive the non-halting timeout error
    rather than an exception from the cancel attempt.
    """
    started: list[str] = []
    cancelled: list[str] = []
    client = Client(_slow_server(started, cancelled))
    attempts: list = []

    async def failing_cancel(request_id, reason=None):
        attempts.append(request_id)
        raise RuntimeError("cancel send failed")

    async with client:
        # The tool call times out (ids recorded by _record_call_ids), then the
        # cancel notification send itself fails.
        client.cancel = failing_cancel
        results = await dispatch_tool_calls(
            client, [("slow", {"tag": "a"})], call_timeout=0.2
        )

        # The cancel was attempted even though sending it failed.
        await _wait_for(lambda: len(attempts) == 1)
        assert len(attempts) == 1
        assert results[0].is_error is True
        text = results[0].content[0]
        assert isinstance(text, TextContent)
        assert "timed out" in text.text
        assert "slow" in text.text
