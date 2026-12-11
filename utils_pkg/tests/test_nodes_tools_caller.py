#!/usr/bin/env python3
"""
Tests for the shared MCP tools caller node.

File: utils_pkg/tests/test_nodes_tools_caller.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from types import SimpleNamespace
from typing import Any, Literal, cast

from fastmcp.client.client import CallToolResult
from klea_utils.client_context import ClientContext
from klea_utils.graph.context import KleaRunContext
from klea_utils.mcp.permission_hitl import PathDecision, PermissionResponse
from klea_utils.mcp.schemas import ToolCallSchema, ToolInfo
from klea_utils.nodes.context import ToolCallerContext
from klea_utils.nodes.tools_caller import ToolsCallerNode
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command
from mcp.types import ImageContent
from pydantic import BaseModel, Field


class MiniState(BaseModel):
    tool_calls: list[ToolCallSchema] = Field(default_factory=list)
    tool_results: list[CallToolResult] = Field(default_factory=list)
    access_level: str = "full"
    allowed_dirs: list[str] = Field(default_factory=list)
    allowed_files: list[str] = Field(default_factory=list)
    project_root: str = ""


class FakeMCPClient:
    """Minimal MCP client fake recording calls made to it."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return False

    async def call_tool(self, name, arguments, raise_on_error=False, timeout=None):
        self.calls.append((name, arguments))
        return CallToolResult(content=[], structured_content=None, meta=None)


def _make_node(
    client: FakeMCPClient | None = None,
    tool_infos: dict | None = None,
    post_dispatch=None,
    permission_policy: Literal["deny", "ask"] = "deny",
    mcp_session_pool=None,
) -> ToolsCallerNode:
    return ToolsCallerNode(
        logger=logging.getLogger("test"),
        label="Running tools",
        mcp_client=client,
        tool_infos=tool_infos,
        post_dispatch=post_dispatch,
        permission_policy=permission_policy,
        mcp_session_pool=mcp_session_pool,
    )


def _record_stream(node: ToolsCallerNode, events: list[dict]) -> None:
    """Swap the node's stream writer for a recorder (test-only)."""
    cast(Any, node).write_custom_stream = events.append


def _ctx(results: list[CallToolResult]) -> ToolCallerContext:
    """Build a per-run context carrying the given tool results."""
    ctx = ToolCallerContext()
    ctx.tool_results = results
    return ctx


def _retry_state(
    *,
    counts: dict[int, int] | None = None,
    plan=None,
    step: int = 1,
) -> Any:
    """Build a minimal state for the ``retry_count`` cases.

    ``MiniState`` has no ``tool_retry_counts`` field, so these cases use a
    ``SimpleNamespace``: the utils-local step resolver reads the retry counts,
    the plan's current step and the tool calls off the state.
    """
    return SimpleNamespace(
        tool_calls=[ToolCallSchema(tool="a", step=step)],
        tool_results=[CallToolResult(content=[], structured_content=None, meta=None)],
        tool_retry_counts=counts or {},
        plan=plan,
    )


class _StepTwoPlan:
    """Stand-in plan whose current step is step number 2."""

    def current_step(self):
        return SimpleNamespace(step_number=2)


def test_retry_count_defaults_to_zero_without_plan():
    """A first attempt on a plan-less state reports ``retry_count`` 0."""
    node = _make_node(client=FakeMCPClient())
    state = _retry_state()
    ctx = _ctx(state.tool_results)

    entries = node._compute_displays(state, ctx)
    assert entries
    assert [entry["retry_count"] for entry in entries] == [0]

    inspect = node._get_inspect(state, ctx)
    assert inspect is not None
    assert inspect.details["retry_count"] == 0

    running = node._get_running_tools(state)
    assert running is not None
    assert running.details["retry_count"] == 0

    status = node._get_status(state, ctx)
    assert status is not None
    assert status.details["retry_count"] == 0


def test_retry_count_counts_recorded_failures_without_plan():
    """Two recorded failures report ``retry_count`` 2."""
    node = _make_node(client=FakeMCPClient())
    state = _retry_state(counts={1: 2})
    ctx = _ctx(state.tool_results)

    entries = node._compute_displays(state, ctx)
    assert entries
    assert [entry["retry_count"] for entry in entries] == [2]

    inspect = node._get_inspect(state, ctx)
    assert inspect is not None
    assert inspect.details["retry_count"] == 2

    running = node._get_running_tools(state)
    assert running is not None
    assert running.details["retry_count"] == 2

    status = node._get_status(state, ctx)
    assert status is not None
    assert status.details["retry_count"] == 2


def test_retry_count_prefers_plan_current_step():
    """The utils-local step resolver prefers the plan's current step."""
    node = _make_node(client=FakeMCPClient())
    state = _retry_state(counts={2: 1}, plan=_StepTwoPlan())
    ctx = _ctx(state.tool_results)

    entries = node._compute_displays(state, ctx)
    assert entries
    assert [entry["retry_count"] for entry in entries] == [1]

    inspect = node._get_inspect(state, ctx)
    assert inspect is not None
    assert inspect.details["retry_count"] == 1

    running = node._get_running_tools(state)
    assert running is not None
    assert running.details["retry_count"] == 1

    status = node._get_status(state, ctx)
    assert status is not None
    assert status.details["retry_count"] == 1


async def test_disabled_server_call_is_refused_and_not_dispatched():
    """The caller passes the chat's disabled servers to dispatch (#226)."""

    class DisabledState(MiniState):
        disabled_mcp_servers: list[str] = Field(default_factory=lambda: ["nml"])

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={
            "bundled_read": ToolInfo(server="bundled"),
            "nml_list": ToolInfo(server="nml"),
        },
    )
    _record_stream(node, [])
    state = DisabledState(
        tool_calls=[
            ToolCallSchema(tool="bundled_read"),
            ToolCallSchema(tool="nml_list"),
        ]
    )

    updates = await node.execute(state)

    assert [r.is_error for r in updates["tool_results"]] == [False, True]
    assert client.calls == [("bundled_read", {})]


async def test_skips_when_no_tool_calls_or_client():
    """No calls (or no client): the node is skipped entirely, no events."""
    node = _make_node()
    events: list[dict] = []
    _record_stream(node, events)
    assert await node.execute(MiniState()) == {}
    assert events == []

    node = _make_node(client=FakeMCPClient())
    _record_stream(node, events)
    assert await node.execute(MiniState()) == {}
    assert events == []


async def test_pre_exec_gates_on_tool_calls_and_client():
    client = FakeMCPClient()
    ctx = _ctx([])
    node = _make_node(client=client)
    assert node._pre_exec(MiniState(tool_calls=[ToolCallSchema(tool="a")]), ctx) is True
    assert node._pre_exec(MiniState(), ctx) is False
    no_client = _make_node()
    assert (
        no_client._pre_exec(MiniState(tool_calls=[ToolCallSchema(tool="a")]), ctx)
        is False
    )


async def test_forwards_client_context_to_pooled_dispatch(monkeypatch):
    """The node reads the runtime client context and forwards it to the pool."""
    client = FakeMCPClient()
    seen: list[tuple[str, ClientContext | None]] = []

    class Pool:
        async def get(self, session_id, client_context=None):
            seen.append((session_id, client_context))
            return client

    node = _make_node(client=client, mcp_session_pool=Pool())
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller._current_session_id", lambda: "thread-1"
    )
    runtime = SimpleNamespace(
        context=KleaRunContext(client_context=ClientContext(cwd="/tmp/project"))
    )
    monkeypatch.setattr("langgraph.runtime.get_runtime", lambda: runtime)

    await node.execute(MiniState(tool_calls=[ToolCallSchema(tool="a", args={"x": 1})]))

    assert seen == [("thread-1", ClientContext(cwd="/tmp/project"))]


class _StandInStep(BaseModel):
    """Minimal stand-in for a plan step (utils has no agent plan schema)."""

    step_number: int = 1
    status: str = "pending"
    summary: str = "step"


class _StandInPlan(BaseModel):
    """Minimal stand-in for the plan the caller renders in its status pane."""

    step_list: list[_StandInStep] = Field(default_factory=list)
    status: str = "in_progress"
    goal: str = ""
    #: The ``current_numbers`` argument of the last ``render`` call.
    rendered_current: set[int] = Field(default_factory=set)

    def status_heading(self, label: str = "Plan", *, goal: str = "") -> str:
        """Return the pane heading, as ``PlanSchema`` does."""
        return label

    def render(
        self, *, markdown: bool = False, current_numbers: set[int] | None = None
    ) -> str:
        """Render the preformatted pane body, recording the current steps."""
        self.rendered_current = set(current_numbers or set())
        lines = []
        for step in self.step_list:
            marker = "[*]" if step.step_number in self.rendered_current else "[ ]"
            lines.append(f"{marker} Step {step.step_number}: {step.summary}")
        return "\n\n".join(lines)


class _StandInGoal(BaseModel):
    """Minimal stand-in for the run goal object carried on the state."""

    goal: str = ""

    def goal_label(self) -> str:
        """Return the one-line goal label, as ``GoalSchema.goal_label`` does."""
        text = " ".join(self.goal.split())
        if not text:
            return ""
        if len(text) > 80:
            text = text[:77].rstrip() + "..."
        return f"Goal: {text}"


class _PlanState(MiniState):
    plan: _StandInPlan = Field(default_factory=_StandInPlan)
    goal: _StandInGoal | None = None


async def test_running_section_marks_dispatched_plan_steps():
    """The round-start plan section highlights the batch's steps.

    Render-only: the plan itself is untouched, only the dispatched pending
    steps are marked current, and a later plan event is not pre-empted.
    """
    plan = _StandInPlan(
        step_list=[
            _StandInStep(step_number=1, summary="one"),
            _StandInStep(step_number=2, summary="two"),
            _StandInStep(step_number=3, summary="three"),
        ]
    )
    state = _PlanState(
        plan=plan,
        tool_calls=[
            ToolCallSchema(tool="a", step=1),
            ToolCallSchema(tool="b", step=2),
        ],
    )
    client = FakeMCPClient()
    node = _make_node(client=client)
    events: list[dict] = []
    _record_stream(node, events)

    await node.execute(state)

    plan_events = [e for e in events if e["data"].get("key") == "plan"]
    assert len(plan_events) == 1
    data = plan_events[0]["data"]
    assert data["heading"] == "Plan"
    assert data["summary"] == "3 step(s); status=in_progress"
    assert data["preformatted"] is True
    # Only the dispatched steps are marked current, not the other pending one.
    assert plan.rendered_current == {1, 2}
    display = data["display"]
    assert "[*] Step 1: one" in display
    assert "[*] Step 2: two" in display
    assert "[ ] Step 3: three" in display
    # Render-only: no plan or step status write.
    assert plan.status == "in_progress"
    assert [step.status for step in plan.step_list] == ["pending"] * 3


async def test_running_section_renders_goal_line_before_steps():
    """A goal-bearing plan puts the goal line first, before the steps."""
    plan = _StandInPlan(
        goal="Implement the feature",
        step_list=[
            _StandInStep(step_number=1, summary="one"),
            _StandInStep(step_number=2, summary="two"),
        ],
    )
    state = _PlanState(
        plan=plan,
        goal=_StandInGoal(goal="Implement the feature"),
        tool_calls=[
            ToolCallSchema(tool="a", step=1),
            ToolCallSchema(tool="b", step=2),
        ],
    )
    node = _make_node(client=FakeMCPClient())
    events: list[dict] = []
    _record_stream(node, events)

    await node.execute(state)

    data = next(e for e in events if e["data"].get("key") == "plan")["data"]
    display = data["display"]
    lines = display.splitlines()
    assert lines[0].startswith("Goal:")
    assert "Implement the feature" in lines[0]
    assert "[*] Step 1: one" in display
    assert "[*] Step 2: two" in display
    # The goal line precedes the rendered steps.
    assert display.index("Goal:") < display.index("[*] Step 1: one")


async def test_running_section_collapses_over_long_goal():
    """An over-long goal collapses to one line, <= 80 chars, ending '...'."""
    long_goal = "first line\nsecond line\n" + " ".join(["word"] * 40)
    plan = _StandInPlan(
        goal=long_goal,
        step_list=[_StandInStep(step_number=1, summary="one")],
    )
    state = _PlanState(
        plan=plan,
        goal=_StandInGoal(goal=long_goal),
        tool_calls=[ToolCallSchema(tool="a", step=1)],
    )
    node = _make_node(client=FakeMCPClient())
    events: list[dict] = []
    _record_stream(node, events)

    await node.execute(state)

    data = next(e for e in events if e["data"].get("key") == "plan")["data"]
    display = data["display"]
    goal_line = display.splitlines()[0]
    assert goal_line.startswith("Goal:")
    goal_text = goal_line.split("Goal:", 1)[1].strip()
    assert goal_text.endswith("...")
    assert len(goal_text) <= 80
    # The multi-line goal is collapsed onto the single first line.
    assert "first line\nsecond line" not in display
    assert "[*] Step 1: one" in display


async def test_running_section_without_goal_has_no_goal_line():
    """A plan without a goal emits no ``Goal:`` line."""
    plan = _StandInPlan(
        step_list=[_StandInStep(step_number=1, summary="one")],
    )
    state = _PlanState(
        plan=plan,
        tool_calls=[ToolCallSchema(tool="a", step=1)],
    )
    node = _make_node(client=FakeMCPClient())
    events: list[dict] = []
    _record_stream(node, events)

    await node.execute(state)

    data = next(e for e in events if e["data"].get("key") == "plan")["data"]
    assert "Goal:" not in data["display"]


async def test_running_section_without_plan_emits_no_plan_entry():
    """A state without a plan (Klea RAG) emits no plan entry and no error."""
    client = FakeMCPClient()
    node = _make_node(client=client)
    events: list[dict] = []
    _record_stream(node, events)

    await node.execute(MiniState(tool_calls=[ToolCallSchema(tool="a", step=1)]))

    assert [e for e in events if e["data"].get("key") == "plan"] == []


async def test_dispatches_and_returns_tool_results():
    client = FakeMCPClient()
    node = _make_node(client=client)
    events: list[dict] = []
    _record_stream(node, events)

    state = MiniState(
        tool_calls=[
            ToolCallSchema(tool="a", args={"x": 1}),
            ToolCallSchema(tool="b", args={"y": 2}),
        ]
    )
    updates = await node.execute(state)

    assert [r.is_error for r in updates["tool_results"]] == [False, False]
    assert client.calls == [("a", {"x": 1}), ("b", {"y": 2})]
    event_types = [e["type"] for e in events]
    # A running ``state`` event precedes the gates and is re-emitted once the
    # calls are sent; the end ``state`` and the trailing chat-renderable
    # ``tool`` event follow.
    assert event_types == ["progress", "state", "state", "inspect", "state", "tool"]

    running = events[1]["data"]
    assert running["display"] == "- **a**: running\n- **b**: running"
    assert running["heading"] == "Tool Execution"
    assert running["details"]["running_calls"] == []
    sent = events[2]["data"]
    assert sent["display"] == running["display"]
    assert [c["tool"] for c in sent["details"]["running_calls"]] == ["a", "b"]

    info = events[3]["data"]
    assert info["summary"] == "Called 2 tool(s), 2 succeeded"
    assert info["details"]["tool_names"] == ["a", "b"]
    assert info["details"]["failed_calls"] == 0
    assert info["details"]["tool_calls"][0]["tool"] == "a"
    status = events[4]["data"]
    assert status["display"] == "- **a**: ok x1\n- **b**: ok x1"


async def test_streaming_uses_shared_hooks():
    """A bare AbstractLangGraphNode subclass emits info/debug/status via the
    base streaming contract, and never emits a usage event (LLM-only)."""
    from klea_utils.nodes.abstract import AbstractLangGraphNode, NodeStreamData
    from klea_utils.nodes.context import NodeContext

    class BareNode(AbstractLangGraphNode[BaseModel, dict[str, Any], NodeContext]):
        async def execute(self, state):
            ctx = NodeContext()
            self._pre_exec_stream(ctx)
            self._post_exec_stream(state, ctx)
            return {}

        def _get_inspect(self, state, ctx) -> NodeStreamData:
            return NodeStreamData(summary="inspect-summary", details={"k": "v"})

        def _get_status(self, state, ctx) -> NodeStreamData:
            return NodeStreamData(summary="status-summary", display="**status**")

    node = BareNode(logging.getLogger("test"), "Bare")
    events: list[dict] = []
    cast(Any, node).write_custom_stream = events.append

    await node.execute(MiniState())

    event_types = [e["type"] for e in events]
    assert event_types == ["progress", "inspect", "state"]
    assert "usage" not in event_types
    assert events[1]["data"]["summary"] == "inspect-summary"


async def test_client_cwd_is_default_project_root(monkeypatch, tmp_path):
    """With no checkpointed root, the client cwd is the effective root."""
    root = tmp_path / "client-project"
    root.mkdir()

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"read_file": ToolInfo(checkpaths=["path"])},
    )
    _record_stream(node, [])
    runtime = SimpleNamespace(
        context=KleaRunContext(client_context=ClientContext(cwd=str(root)))
    )
    monkeypatch.setattr("langgraph.runtime.get_runtime", lambda: runtime)

    updates = await node.execute(
        MiniState(tool_calls=[ToolCallSchema(tool="read_file", args={"path": "a.txt"})])
    )

    assert updates["tool_results"][0].is_error is False
    assert client.calls == [("read_file", {"path": str(root / "a.txt")})]


async def test_state_project_root_overrides_client_cwd(monkeypatch, tmp_path):
    """An explicit /cwd root wins over the client cwd."""
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    client_cwd = tmp_path / "client"
    client_cwd.mkdir()

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"read_file": ToolInfo(checkpaths=["path"])},
    )
    _record_stream(node, [])
    runtime = SimpleNamespace(
        context=KleaRunContext(client_context=ClientContext(cwd=str(client_cwd)))
    )
    monkeypatch.setattr("langgraph.runtime.get_runtime", lambda: runtime)

    updates = await node.execute(
        MiniState(
            project_root=str(explicit),
            tool_calls=[ToolCallSchema(tool="read_file", args={"path": "a.txt"})],
        )
    )

    assert updates["tool_results"][0].is_error is False
    assert client.calls == [("read_file", {"path": str(explicit / "a.txt")})]


async def test_denies_path_arg_without_server_call(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.touch()

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
    )
    _record_stream(node, [])

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    updates = await node.execute(state)

    result = updates["tool_results"][0]
    assert result.is_error
    assert "denied" in str(result.content)
    assert client.calls == []


async def test_state_project_root_is_the_gate_boundary(tmp_path):
    """The permission boundary is ``state.project_root`` (empty -> cwd)."""
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "file.txt"
    inside.touch()

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
    )
    _record_stream(node, [])

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(inside)})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert client.calls == [("list_files", {"path": str(inside)})]


def _approve(
    directory: str,
    decision: Literal["once", "session", "deny", "not_a_path"] = "session",
):
    def _interrupt(payload, response_schema=None):
        return PermissionResponse(
            decisions=[PathDecision(key=directory, decision=decision)]
        )

    return _interrupt


def _outside_dirs(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    return root, outside


async def test_ask_policy_session_approval_persists(tmp_path, monkeypatch):
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt", _approve(str(outside), "session")
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert updates["allowed_dirs"] == [str(outside)]
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_ask_policy_once_is_not_persisted(tmp_path, monkeypatch):
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt", _approve(str(outside), "once")
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert "allowed_dirs" not in updates
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_ask_policy_denial_blocks_call(tmp_path, monkeypatch):
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt", _approve(str(outside), "deny")
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    updates = await node.execute(state)

    result = updates["tool_results"][0]
    assert result.is_error
    assert "denied by the user" in str(result.content)
    assert client.calls == []


async def test_ask_policy_cancel_denies_call(tmp_path, monkeypatch):
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt",
        lambda payload, response_schema=None: PermissionResponse(action="cancel"),
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error
    assert client.calls == []


async def test_ask_policy_no_request_skips_interrupt(tmp_path, monkeypatch):
    root, _ = _outside_dirs(tmp_path)
    (root / "inside.txt").touch()
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])

    def _boom(payload, response_schema=None):  # pragma: no cover
        raise AssertionError("interrupt called with no outside path")

    monkeypatch.setattr("klea_utils.nodes.tools_caller.interrupt", _boom)
    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(root)})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert client.calls == [("list_files", {"path": str(root)})]


async def test_ask_policy_preapproved_dir_skips_interrupt(tmp_path, monkeypatch):
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])

    def _boom(payload, response_schema=None):  # pragma: no cover
        raise AssertionError("interrupt called for an already-approved directory")

    monkeypatch.setattr("klea_utils.nodes.tools_caller.interrupt", _boom)
    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        allowed_dirs=[str(outside)],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_invalid_tool_names_rejected_without_server_call():
    """Empty/unknown tool names never reach the server (weak-model guard)."""
    client = FakeMCPClient()
    node = _make_node(client=client, tool_infos={"read": ToolInfo()})
    _record_stream(node, [])

    state = MiniState(
        tool_calls=[
            ToolCallSchema(tool=""),
            ToolCallSchema(tool="nonexistent", args={"x": 1}),
            ToolCallSchema(tool="read"),
        ]
    )
    updates = await node.execute(state)

    results = updates["tool_results"]
    assert [r.is_error for r in results] == [True, True, False]
    assert "Unknown tool" in str(results[0].content)
    assert "Unknown tool" in str(results[1].content)
    # Only the valid call was dispatched, in its original position.
    assert client.calls == [("read", {})]


async def test_empty_tool_name_rejected_without_catalogue():
    """With no catalogue, an empty name is still rejected before dispatch."""
    client = FakeMCPClient()
    node = _make_node(client=client, tool_infos=None)
    _record_stream(node, [])

    state = MiniState(tool_calls=[ToolCallSchema(tool=""), ToolCallSchema(tool="any")])
    updates = await node.execute(state)

    assert [r.is_error for r in updates["tool_results"]] == [True, False]
    assert client.calls == [("any", {})]


async def test_access_level_gate_denies_read_only():
    """read_only denies a destructive tool at dispatch (ADR-0037)."""
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={
            "read": ToolInfo(read_only=True),
            "delete": ToolInfo(destructive=True),
        },
    )
    _record_stream(node, [])

    state = MiniState(
        access_level="read_only",
        tool_calls=[ToolCallSchema(tool="read"), ToolCallSchema(tool="delete")],
    )
    updates = await node.execute(state)

    assert [r.is_error for r in updates["tool_results"]] == [False, True]
    assert client.calls == [("read", {})]


async def test_running_calls_skip_calls_denied_by_a_gate():
    """A denied call is never reported as still running (#259 review).

    The section emitted before dispatch lists no running calls; the one
    re-emitted at dispatch lists only the call that reached the server.
    """
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={
            "read": ToolInfo(read_only=True),
            "delete": ToolInfo(destructive=True),
        },
    )
    events: list[dict] = []
    _record_stream(node, events)

    state = MiniState(
        access_level="read_only",
        tool_calls=[ToolCallSchema(tool="read"), ToolCallSchema(tool="delete")],
    )
    await node.execute(state)

    running = [
        e["data"]["details"]["running_calls"]
        for e in events
        if e.get("type") == "state"
        and "running_calls" in (e.get("data") or {}).get("details", {})
    ]
    assert running == [[], [{"tool": "read", "title": "read", "call": "read()"}]]


async def test_access_level_gate_full_allows():
    client = FakeMCPClient()
    node = _make_node(client=client, tool_infos={"delete": ToolInfo(destructive=True)})
    _record_stream(node, [])

    state = MiniState(access_level="full", tool_calls=[ToolCallSchema(tool="delete")])
    updates = await node.execute(state)

    assert [r.is_error for r in updates["tool_results"]] == [False]
    assert client.calls == [("delete", {})]


async def test_post_dispatch_callback_extras():
    client = FakeMCPClient()

    def post_dispatch(state, results):
        return {"plan_status": "done"}

    node = _make_node(client=client, post_dispatch=post_dispatch)
    _record_stream(node, [])

    state = MiniState(tool_calls=[ToolCallSchema(tool="a")])
    updates = await node.execute(state)

    assert updates["tool_results"]
    assert updates["plan_status"] == "done"


async def test_post_dispatch_can_update_plan_step():
    class Step(BaseModel):
        status: str = "pending"

    class PlanLike(BaseModel):
        current_step_index: int = 0
        step_list: list[Step] = Field(default_factory=list)

    class AgentState(MiniState):
        plan: PlanLike = Field(default_factory=PlanLike)

    client = FakeMCPClient()

    def post_dispatch(state, results):
        step = state.plan.step_list[state.plan.current_step_index]
        step.status = "done"
        state.plan.current_step_index += 1
        return {"plan": state.plan}

    node = _make_node(client=client, post_dispatch=post_dispatch)
    _record_stream(node, [])

    plan = PlanLike(step_list=[Step()])
    state = AgentState(tool_calls=[ToolCallSchema(tool="a")], plan=plan)
    updates = await node.execute(state)

    assert updates["plan"].step_list[0].status == "done"
    assert updates["plan"].current_step_index == 1


def test_get_status_lists_tool_outcomes_with_titles():
    """Status pane shows executed tools with a title and ok/failed counts."""
    node = _make_node(tool_infos={"a": ToolInfo(title="Alpha tool")})
    state = MiniState(tool_calls=[ToolCallSchema(tool="a"), ToolCallSchema(tool="b")])
    results = [
        CallToolResult(content=[], structured_content=None, meta=None, is_error=False),
        CallToolResult(content=[], structured_content=None, meta=None, is_error=True),
    ]

    status = node._get_status(state, _ctx(results))

    assert status is not None
    assert status.heading == "Tool Execution"
    assert status.summary == "Called 2 tool(s)"
    assert status.display == "- **Alpha tool**: ok x1\n- **b**: failed x1"


def test_get_status_none_without_tool_calls():
    """An empty round emits no status section."""
    node = _make_node()

    assert node._get_status(MiniState(), _ctx([])) is None


def test_get_status_skips_empty_name_calls():
    """A call with an empty name is not rendered as a meaningless '****: error'."""
    node = _make_node(tool_infos={"read": ToolInfo(title="Read file")})
    state = MiniState(tool_calls=[ToolCallSchema(tool=""), ToolCallSchema(tool="read")])
    results = [
        CallToolResult(content=[], structured_content=None, meta=None, is_error=True),
        CallToolResult(content=[], structured_content=None, meta=None, is_error=False),
    ]

    status = node._get_status(state, _ctx(results))

    assert status is not None
    assert status.display == "- **Read file**: ok x1"


def test_get_status_none_when_all_names_empty():
    """An all-empty-name round emits no status section."""
    node = _make_node()
    state = MiniState(tool_calls=[ToolCallSchema(tool="")])
    results = [
        CallToolResult(content=[], structured_content=None, meta=None, is_error=True)
    ]

    assert node._get_status(state, _ctx(results)) is None


def test_get_running_tools_lists_tools_with_titles():
    """The pre-dispatch section marks each tool ``running`` (status pane)."""
    node = _make_node(tool_infos={"a": ToolInfo(title="Alpha tool")})
    state = MiniState(
        tool_calls=[
            ToolCallSchema(tool="a", args={"command": "sleep 40"}),
            ToolCallSchema(tool="b"),
        ]
    )

    status = node._get_running_tools(state)

    assert status is not None
    assert status.heading == "Tool Execution"
    assert status.summary == "Running 2 tool(s)"
    assert status.display == "- **Alpha tool**: running\n- **b**: running"
    # Before the gates have passed no call counts as sent to the server.
    assert status.details["running_calls"] == []

    # Once dispatched, each call is listed so a stopped run can say what was
    # left running.
    status = node._get_running_tools(state, dispatched=[0, 1])
    assert status is not None
    assert status.details["running_calls"] == [
        {"tool": "a", "title": "Alpha tool", "call": 'a(command="sleep 40")'},
        {"tool": "b", "title": "b", "call": "b()"},
    ]


def test_get_running_tools_none_without_tool_calls():
    assert _make_node()._get_running_tools(MiniState()) is None


def test_get_running_tools_skips_empty_name_calls():
    """Matches ``_get_status``: an empty-name call is not rendered."""
    node = _make_node(tool_infos={"read": ToolInfo(title="Read file")})
    state = MiniState(tool_calls=[ToolCallSchema(tool=""), ToolCallSchema(tool="read")])

    status = node._get_running_tools(state)

    assert status is not None
    assert status.display == "- **Read file**: running"


def test_tool_display_entries_for_diff_and_text():
    """Renders a fenced diff for file edits and passthrough text otherwise."""
    node = _make_node(tool_infos={"edit_file": ToolInfo(title="Edit file")})
    tool_calls = [ToolCallSchema(tool="edit_file"), ToolCallSchema(tool="other")]
    results = [
        CallToolResult(
            content=[],
            structured_content={
                "path": "a.txt",
                "diff": "+hello",
                "additions": 1,
                "deletions": 0,
            },
            meta=None,
        ),
        CallToolResult(
            content=[], structured_content={"display": "42 files"}, meta=None
        ),
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-diff"
    assert entries[0]["header"] == "Edit file: a.txt (+1/-0)"
    assert entries[0]["data"] == "+hello"
    assert entries[0]["meta"] == {"path": "a.txt", "additions": 1, "deletions": 0}
    assert entries[0]["display"] == "```diff\n+hello\n```"
    assert entries[1]["mime"] == "text/markdown"
    assert entries[1]["data"] == "42 files"


def test_tool_display_entries_for_code_and_self_describing():
    """``code`` maps to ``text/x-<lang>``; a display dict is passed through."""
    node = _make_node()
    tool_calls = [ToolCallSchema(tool="code_tool"), ToolCallSchema(tool="rich")]
    results = [
        CallToolResult(
            content=[],
            structured_content={"code": "print(1)", "language": "python"},
            meta=None,
        ),
        CallToolResult(
            content=[],
            structured_content={
                "display": {
                    "mime": "image/png",
                    "data": "AAAA",
                    "meta": {"uri": "file:///tmp/x.png"},
                }
            },
            meta=None,
        ),
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-python"
    assert entries[0]["data"] == "print(1)"
    assert entries[0]["meta"] == {"language": "python"}
    assert entries[1]["mime"] == "image/png"
    assert entries[1]["data"] == "AAAA"
    assert entries[1]["meta"] == {"uri": "file:///tmp/x.png"}
    assert entries[1]["display"] == "[image/png data, 4 bytes]"


def test_tool_display_entries_from_image_content_block():
    """A typed MCP ImageContent is surfaced using its mimeType."""
    node = _make_node()
    tool_calls = [ToolCallSchema(tool="plot")]
    results = [
        CallToolResult(
            content=[ImageContent(type="image", data="BBBB", mime_type="image/png")],
            structured_content=None,
            meta=None,
        )
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "image/png"
    assert entries[0]["data"] == "BBBB"
    assert entries[0]["meta"] == {"binary": True}


def test_tool_display_entries_include_errors_and_empty():
    node = _make_node()
    tool_calls = [ToolCallSchema(tool="a"), ToolCallSchema(tool="b")]
    results = [
        CallToolResult(
            content=[], structured_content={"diff": "+x"}, meta=None, is_error=True
        ),
        CallToolResult(content=[], structured_content=None, meta=None),
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert len(entries) == 2
    assert entries[0]["mime"] == "text/x-diff"
    assert entries[0]["is_error"] is True
    assert entries[1]["mime"] == "text/x-shell"
    assert entries[1]["data"] == "b()"
    assert entries[1]["is_error"] is False


def test_destructive_tool_without_convention_gets_shell_fallback():
    """A destructive tool with no display convention shows its call."""
    node = _make_node(
        tool_infos={"delete_object": ToolInfo(title="Delete object", destructive=True)}
    )
    tool_calls = [
        ToolCallSchema(tool="delete_object", args={"bucket": "prod", "key": "data.csv"})
    ]
    results = [CallToolResult(content=[], structured_content=None, meta=None)]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-shell"
    assert entries[0]["header"] == "Delete object"
    assert entries[0]["data"] == 'delete_object(bucket="prod", key="data.csv")'
    assert entries[0]["display"] == (
        '```shell\ndelete_object(bucket="prod", key="data.csv")\n```'
    )
    assert entries[0]["is_error"] is False


def test_destructive_fallback_summarises_long_arguments():
    """Long/newline argument values are truncated to keep the line short."""
    node = _make_node(tool_infos={"doomed": ToolInfo(title="Doomed", destructive=True)})
    tool_calls = [ToolCallSchema(tool="doomed", args={"blob": "x" * 500})]
    results = [CallToolResult(content=[], structured_content=None, meta=None)]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["data"].startswith('doomed(blob="xxxx')
    assert entries[0]["data"].endswith('...")')
    assert "\n" not in entries[0]["data"]


def test_non_destructive_tool_without_convention_gets_call_line_entry():
    """A non-destructive tool with no display convention still gets an entry."""
    node = _make_node(tool_infos={"safe": ToolInfo(title="Safe")})
    tool_calls = [ToolCallSchema(tool="safe", args={"x": 1})]
    results = [CallToolResult(content=[], structured_content=None, meta=None)]

    entries = node._tool_display_entries(tool_calls, results)

    assert len(entries) == 1
    assert entries[0]["mime"] == "text/x-shell"
    assert entries[0]["header"] == "Safe"
    assert entries[0]["data"] == "safe(x=1)"
    assert entries[0]["is_error"] is False


def test_destructive_declared_display_takes_precedence():
    """A destructive tool's own display convention wins over the fallback."""
    node = _make_node(tool_infos={"delete": ToolInfo(title="Delete", destructive=True)})
    tool_calls = [ToolCallSchema(tool="delete", args={"path": "x"})]
    results = [
        CallToolResult(
            content=[],
            structured_content={"display": {"mime": "text/x-diff", "data": "-gone"}},
            meta=None,
        )
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-diff"
    assert entries[0]["data"] == "-gone"


def test_errored_destructive_result_is_displayed():
    """A failed destructive tool is shown with its declared display."""
    node = _make_node(
        tool_infos={"run_command": ToolInfo(title="Run command", destructive=True)}
    )
    tool_calls = [ToolCallSchema(tool="run_command", args={"command": "pytest"})]
    results = [
        CallToolResult(
            content=[],
            structured_content={
                "display": {
                    "mime": "text/x-shell",
                    "data": "$ pytest\n--- error ---\ntimed out",
                }
            },
            meta=None,
            is_error=True,
        )
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-shell"
    assert entries[0]["data"] == "$ pytest\n--- error ---\ntimed out"
    assert entries[0]["is_error"] is True


def test_errored_destructive_without_display_shows_fallback():
    """A failed destructive tool with no display still shows its call."""
    node = _make_node(
        tool_infos={"delete_object": ToolInfo(title="Delete object", destructive=True)}
    )
    tool_calls = [ToolCallSchema(tool="delete_object", args={"key": "data.csv"})]
    results = [
        CallToolResult(content=[], structured_content=None, meta=None, is_error=True)
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert entries[0]["mime"] == "text/x-shell"
    assert entries[0]["data"] == 'delete_object(key="data.csv")'
    assert entries[0]["is_error"] is True


def test_errored_non_destructive_result_is_displayed_with_is_error():
    """An errored non-destructive result still gets an entry flagged is_error."""
    node = _make_node(tool_infos={"read_file": ToolInfo(title="Read file")})
    tool_calls = [ToolCallSchema(tool="read_file", args={"path": "x"})]
    results = [
        CallToolResult(
            content=[],
            structured_content={"error": "not found"},
            meta=None,
            is_error=True,
        )
    ]

    entries = node._tool_display_entries(tool_calls, results)

    assert len(entries) == 1
    assert entries[0]["mime"] == "text/x-shell"
    assert entries[0]["data"].startswith('read_file(path="x")')
    assert entries[0]["is_error"] is True


def test_post_exec_stream_emits_tool_event():
    """A renderable result produces one ``tool`` event carrying the entries."""
    node = _make_node(tool_infos={"write_file": ToolInfo(title="Write file")})
    events: list[dict] = []
    _record_stream(node, events)
    state = MiniState(tool_calls=[ToolCallSchema(tool="write_file")])
    results = [
        CallToolResult(
            content=[],
            structured_content={
                "path": "a.txt",
                "diff": "+x",
                "additions": 1,
                "deletions": 0,
            },
            meta=None,
        )
    ]

    node._post_exec_stream(state, _ctx(results))

    tool_events = [e for e in events if e["type"] == "tool"]
    assert len(tool_events) == 1
    assert tool_events[0]["data"]["tools"][0]["mime"] == "text/x-diff"


def test_compute_displays_aligned_with_results():
    """Each result yields a display entry; diffs and always-display results are included."""
    node = _make_node(tool_infos={"edit_file": ToolInfo(title="Edit file")})
    state = MiniState(
        tool_calls=[
            ToolCallSchema(tool="edit_file"),
            ToolCallSchema(tool="run_command"),
        ]
    )
    results = [
        CallToolResult(
            content=[],
            structured_content={
                "path": "a.txt",
                "diff": "+x",
                "additions": 1,
                "deletions": 0,
            },
            meta=None,
        ),
        CallToolResult(
            content=[],
            structured_content={"stdout": "hi", "returncode": 0, "error": ""},
            meta=None,
        ),
    ]

    entries = node._compute_displays(state, _ctx(results))

    assert len(entries) == 2
    assert entries[0]["mime"] == "text/x-diff"


class _GraphState(BaseModel):
    tool_calls: list[ToolCallSchema] = Field(default_factory=list)
    tool_results: list[CallToolResult] = Field(default_factory=list)
    allowed_dirs: list[str] = Field(default_factory=list)
    project_root: str = ""


async def test_interrupt_resume_persists_session_directory(tmp_path):
    """The ask policy pauses via interrupt, then resumes with a session allow."""
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    cast(Any, node).write_custom_stream = lambda ev: None

    workflow = StateGraph(_GraphState)
    workflow.add_node("caller", node.execute)
    workflow.add_edge(START, "caller")
    workflow.add_edge("caller", END)
    compiled = workflow.compile(checkpointer=InMemorySaver())
    config: RunnableConfig = {"configurable": {"thread_id": "t"}}

    await compiled.ainvoke(
        _GraphState(
            project_root=str(root),
            tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
        ),
        config=config,
    )
    # Paused at the permission interrupt: nothing dispatched yet.
    assert client.calls == []
    snapshot = await compiled.aget_state(config)
    interrupts = [intr for task in snapshot.tasks for intr in task.interrupts]
    assert interrupts and interrupts[0].value["kind"] == "permission"

    resumed = await compiled.ainvoke(
        Command(resume={"decisions": [{"key": str(outside), "decision": "session"}]}),
        config=config,
    )

    assert resumed["tool_results"][0].is_error is False
    assert resumed["allowed_dirs"] == [str(outside)]
    assert client.calls == [("list_files", {"path": str(outside)})]


async def test_ask_policy_sensitive_session_persists_file(tmp_path, monkeypatch):
    """A sensitive file approved for the session is persisted to allowed_files."""
    root = tmp_path / "root"
    root.mkdir()
    env = root / ".env"
    env.write_text("K=1")
    resolved = str(env.resolve())

    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"read_file": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    _record_stream(node, [])
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt", _approve(resolved, "session")
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="read_file", args={"path": ".env"})],
    )
    updates = await node.execute(state)

    assert updates["tool_results"][0].is_error is False
    assert updates["allowed_files"] == [resolved]
    assert "allowed_dirs" not in updates
    assert client.calls == [("read_file", {"path": resolved})]


async def test_ask_policy_emits_permission_inspect(tmp_path, monkeypatch):
    """A resolved permission ask is recorded as an inspect entry."""
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    events: list[dict] = []
    _record_stream(node, events)
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt", _approve(str(outside), "session")
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    await node.execute(state)

    permission = [
        event
        for event in events
        if event.get("type") == "inspect"
        and event["data"]["heading"] == "Path permission"
    ]
    assert len(permission) == 1
    details = permission[0]["data"]["details"]
    assert details["resolution"]["allowed_session"] == [str(outside)]
    request = details["requests"][0]
    assert request["key"] == str(outside)
    assert request["kind"] == "outside"
    assert request["path"] == str(outside)
    assert request["directory"] == str(outside)
    assert request["path_display"] == str(outside)
    assert request["directory_display"] == str(outside)
    assert request["raw_preview"] == str(outside)
    assert request["path_length"] == len(str(outside))
    assert request["directory_length"] == len(str(outside))
    assert request["source"] == "checkpaths:path"


async def test_ask_policy_not_a_path_is_reported_as_dismissed(tmp_path, monkeypatch):
    """A "not a path" decision is not counted as a denial in the audit summary."""
    root, outside = _outside_dirs(tmp_path)
    client = FakeMCPClient()
    node = _make_node(
        client=client,
        tool_infos={"list_files": ToolInfo(meta={"checkpaths": ["path"]})},
        permission_policy="ask",
    )
    events: list[dict] = []
    _record_stream(node, events)
    monkeypatch.setattr(
        "klea_utils.nodes.tools_caller.interrupt",
        _approve(str(outside), "not_a_path"),
    )

    state = MiniState(
        project_root=str(root),
        tool_calls=[ToolCallSchema(tool="list_files", args={"path": str(outside)})],
    )
    await node.execute(state)

    permission = [
        event
        for event in events
        if event.get("type") == "inspect"
        and event["data"]["heading"] == "Path permission"
    ]
    assert len(permission) == 1
    assert (
        permission[0]["data"]["summary"]
        == "Path permission: 0 allowed, 0 denied, 1 not a path"
    )
