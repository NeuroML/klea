"""Wiring tests for the scientific-mode gates (ADR-0065).

These tests are strictly offline: they reuse the dummy-model agent factory
from ``test_general_path_graph.py`` (no network, no model calls, no retrieval
stores) and drive the new gate routers directly on synthetic state objects
whose ``mode.resolved`` is ``scientific`` or ``general``.
"""

from __future__ import annotations

import importlib.util
import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

RETRIEVING_EVIDENCE = "Retrieving evidence"
VERIFYING_CLAIMS = "Verifying claims"

_SIBLING = Path(__file__).with_name("test_general_path_graph.py")


def _load_general_path_helpers():
    """Load the sibling general-path test module without importing it."""
    spec = importlib.util.spec_from_file_location(
        "_scientific_wiring_general_path", _SIBLING
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


async def _build_agent(monkeypatch):
    """Build the dummy-model agent, making sure the graph is wired."""
    helpers = _load_general_path_helpers()
    agent = await _maybe_await(helpers._build_agent(monkeypatch))
    if not hasattr(agent, "_retrieving_evidence_node"):
        await _maybe_await(agent._create_graph())
    return agent


async def _compile(monkeypatch):
    helpers = _load_general_path_helpers()
    return await _maybe_await(helpers._compile(monkeypatch))


def _state(resolved):
    """A minimal state carrying only ``mode.resolved`` (no plan needed)."""
    if resolved is None:
        # No mode at all: ``_scientific_mode`` must fall back to general.
        return SimpleNamespace()
    return SimpleNamespace(mode=SimpleNamespace(resolved=resolved))


def _stub_routers(
    agent,
    monkeypatch,
    *,
    planner="tool",
    review="tool",
    evaluation="reasoning",
    triage="evaluate",
    step_kind="tool",
):
    """Pin the wrapped routers so only the mode gates vary."""

    async def _planner(state):
        return planner

    async def _review(state):
        return review

    async def _evaluation(state):
        return evaluation

    async def _triage_execute(state):
        return triage

    monkeypatch.setattr(agent, "_planner_router", _planner)
    monkeypatch.setattr(agent, "_review_router", _review)
    monkeypatch.setattr(agent, "_evaluation_router", _evaluation)
    monkeypatch.setattr(agent._triage_router_node, "execute", _triage_execute)
    monkeypatch.setattr(agent, "_step_kind", lambda state: step_kind)


@pytest.mark.asyncio
async def test_graph_registers_each_scientific_node_exactly_once(monkeypatch):
    """Both scientific nodes are present once and only once (success criteria)."""
    graph = await _compile(monkeypatch)
    names = [node.name for node in graph.nodes.values()]

    assert names.count(RETRIEVING_EVIDENCE) == 1
    assert names.count(VERIFYING_CLAIMS) == 1

    # No accidental duplicate/renamed variant of either node.
    assert [n for n in names if "retriev" in n.lower()] == [RETRIEVING_EVIDENCE]
    assert [n for n in names if "verif" in n.lower()] == [VERIFYING_CLAIMS]


@pytest.mark.asyncio
async def test_scientific_mode_traverses_both_gates(monkeypatch):
    """Scientific mode walks Planning -> evidence -> execution -> claims -> Evaluating."""
    agent = await _build_agent(monkeypatch)
    _stub_routers(
        agent,
        monkeypatch,
        planner="tool",
        review="tool",
        evaluation="reasoning",
        triage="evaluate",
        step_kind="tool",
    )
    state = _state("scientific")

    # Every execution entry point is diverted to the evidence gate.
    entry = await agent._planner_execution_router(state)
    assert entry == RETRIEVING_EVIDENCE
    assert entry == agent._retrieving_evidence_node.label
    assert await agent._review_execution_router(state) == RETRIEVING_EVIDENCE
    assert await agent._evaluation_execution_router(state) == RETRIEVING_EVIDENCE

    # The evidence gate then picks the execution entry from the step kind.
    # A gate entry always carries a runnable batch; the pre-plan branch
    # (no runnable batch) routes to the Planner and is asserted separately.
    monkeypatch.setattr(agent, "_has_runnable_batch", lambda state: True)

    hop = agent._evidence_router(state)
    assert hop == "tool"
    execution_entry = {
        "tool": agent._tool_call_binder_node.label,
        "reasoning": agent._reasoning_node.label,
    }[hop]
    assert execution_entry == agent._tool_call_binder_node.label

    monkeypatch.setattr(agent, "_step_kind", lambda state: "reasoning")
    assert agent._evidence_router(state) == "reasoning"

    # The pre-plan call (scientific mode, no runnable batch) runs before
    # planning and returns to the Planner.
    preplan = type(state)(mode=state.mode)
    assert agent._reset_router(preplan) == agent._retrieving_evidence_node.label
    # The earlier stub forces a runnable batch for the gate assertions;
    # restore the real no-batch view for the pre-plan routing check.
    monkeypatch.setattr(agent, "_has_runnable_batch", lambda state: False)
    assert agent._evidence_router(preplan) == "planner"
    monkeypatch.setattr(agent, "_has_runnable_batch", lambda state: True)

    # Both post-execution paths go through the claim gate.
    claims = await agent._triage_router(state)
    assert claims == VERIFYING_CLAIMS
    assert claims == agent._verifying_claims_node.label
    assert agent._reasoning_router(state) == VERIFYING_CLAIMS

    traversal = [
        agent._planner_node.label,
        entry,
        execution_entry,
        claims,
        agent._op_evaluator_node.label,
    ]
    assert traversal == [
        "Planning",
        "Retrieving evidence",
        "Binding tool calls",
        "Verifying claims",
        "Evaluating",
    ]


@pytest.mark.asyncio
async def test_scientific_triage_only_gates_the_evaluate_outcome(monkeypatch):
    """``retry``/``replan`` stay untouched even in scientific mode."""
    agent = await _build_agent(monkeypatch)
    _stub_routers(agent, monkeypatch, triage="retry")
    state = _state("scientific")

    assert await agent._triage_router(state) == "retry"

    _stub_routers(agent, monkeypatch, triage="replan")
    assert await agent._triage_router(state) == "replan"


@pytest.mark.asyncio
async def test_general_mode_never_routes_into_scientific_nodes(monkeypatch):
    """General mode keeps the pre-ADR-0065 transitions verbatim."""
    agent = await _build_agent(monkeypatch)
    _stub_routers(
        agent,
        monkeypatch,
        planner="tool",
        review="tool",
        evaluation="reasoning",
        triage="evaluate",
        step_kind="tool",
    )
    scientific_labels = {RETRIEVING_EVIDENCE, VERIFYING_CLAIMS}

    for state in (_state("general"), _state(None)):
        routed = [
            await agent._planner_execution_router(state),
            await agent._review_execution_router(state),
            await agent._evaluation_execution_router(state),
            await agent._triage_router(state),
            agent._reasoning_router(state),
            agent._evidence_router(state),
        ]
        assert not scientific_labels & set(routed), routed

    state = _state("general")
    assert await agent._planner_execution_router(state) == "tool"
    assert await agent._review_execution_router(state) == "tool"
    assert await agent._evaluation_execution_router(state) == "reasoning"
    assert await agent._triage_router(state) == "evaluate"
    assert agent._reasoning_router(state) == "evaluate"
    assert agent._evidence_router(state) == "tool"
    assert agent._reset_router(state) == agent._planner_node.label


@pytest.mark.asyncio
async def test_evaluation_router_honours_the_cannot_ground_ask(monkeypatch):
    """A blocked ``needs_input`` plan reaches the input HITL, not the answer."""
    agent = await _build_agent(monkeypatch)
    _stub_routers(agent, monkeypatch, evaluation="plan_done")
    state = _state("scientific")
    state.plan = SimpleNamespace(status="needs_input")

    assert await agent._evaluation_execution_router(state) == "needs_input"

    state.plan = SimpleNamespace(status="in_progress")
    assert await agent._evaluation_execution_router(state) == "plan_done"
