#!/usr/bin/env python3
"""
Mode-switch direction tests (ADR-0030 invariant 5, plan Phase 1).

Switching is one-way within a session: a general-mode session refuses a later
scientific upgrade with the stable code ``mode_upgrade_refused`` and a fixed
message, writing no ``Mode`` (the session stays general); a scientific ->
general downgrade is allowed and records its reason.  These tests drive both
the graph command (``/mode``) and the task-entry decision node, following the
fixture pattern of ``tests/test_commands.py`` and ``tests/test_mode_router.py``.

File: tests/test_mode_switch.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from typing import Any, cast

import pytest
from klea_agent.commands import build_agent_commands
from klea_agent.nodes.mode_router import (
    MODE_UPGRADE_REFUSED,
    MODE_UPGRADE_REFUSED_MESSAGE,
    ModeDecision,
    decide_mode,
    mode_upgrade_refused,
)
from klea_agent.schemas import KleaAgentState, Mode
from klea_utils.nodes.command import CommandNode
from langchain_core.messages import HumanMessage

logger = logging.getLogger(__name__)


def _state(query: str) -> KleaAgentState:
    """Return a minimal agent state with *query* as the only history entry."""
    return KleaAgentState(query=query, messages=[HumanMessage(content=query)])


def _agent_node(events: list) -> CommandNode:
    """Return the app's command node, recording its stream events in *events*."""
    registry, handlers = build_agent_commands(source_available=False)
    node = CommandNode(logger, "Running command", registry=registry, handlers=handlers)
    cast(Any, node).write_custom_stream = events.append
    return node


def test_mode_upgrade_refused_predicate():
    """Only a general-locked session refuses a scientific upgrade."""
    locked = Mode(requested="general", resolved="general", general_locked=True)
    fresh = Mode(requested="general", resolved="general", general_locked=False)
    scientific = Mode(requested="scientific", resolved="scientific")

    assert mode_upgrade_refused(locked, "scientific")
    assert not mode_upgrade_refused(fresh, "scientific")
    assert not mode_upgrade_refused(scientific, "scientific")
    assert not mode_upgrade_refused(locked, "general")
    assert not mode_upgrade_refused(None, "scientific")


def test_fresh_session_may_enter_scientific():
    """The guard does not block a session that has not gone general yet."""
    assert decide_mode("scientific", source_available=True) == ("scientific", "")
    resolved, note = decide_mode("scientific", source_available=False)
    assert resolved == "general"
    assert note


@pytest.mark.asyncio
async def test_scientific_upgrade_is_refused_and_mode_is_unchanged():
    """/mode scientific on a locked general session writes no mode."""
    events: list = []
    node = _agent_node(events)
    state = _state("/mode scientific")
    state.mode = Mode(requested="general", resolved="general", general_locked=True)

    updates = await node.execute(state)

    assert "mode" not in updates
    assert updates["message_for_user"] == MODE_UPGRADE_REFUSED_MESSAGE
    assert state.mode.resolved == "general"
    assert state.mode.general_locked is True
    inspect = next(e for e in events if e.get("type") == "inspect")
    details = inspect["data"]["details"]
    assert details["error_code"] == MODE_UPGRADE_REFUSED
    assert details["requested"] == "scientific"
    assert details["resolved"] == "general"


@pytest.mark.asyncio
async def test_scientific_to_general_downgrade_succeeds():
    """/mode general downgrades a scientific session and records the reason."""
    events: list = []
    node = _agent_node(events)
    state = _state("/mode general")
    state.mode = Mode(requested="scientific", resolved="scientific")

    updates = await node.execute(state)

    mode = updates["mode"]
    assert mode.requested == "general"
    assert mode.resolved == "general"
    assert mode.assurance == "unverified"
    assert mode.note
    assert mode.general_locked is True
    assert updates["message_for_user"] == mode.note
    # Earlier verdicts are untouched: the handler writes ``mode`` only.
    assert "claim_verification" not in updates


@pytest.mark.asyncio
async def test_downgrade_records_the_reason_given_by_the_user():
    """/mode general <reason> records the reason on the mode note."""
    events: list = []
    node = _agent_node(events)
    state = _state("/mode general the corpus is not approved")
    state.mode = Mode(requested="scientific", resolved="scientific")

    updates = await node.execute(state)

    assert "the corpus is not approved" in updates["mode"].note


@pytest.mark.asyncio
async def test_mode_decision_refuses_an_upgrade_at_task_entry(monkeypatch):
    """The task-entry decision keeps general mode and informs the user."""
    node = ModeDecision(logger, "Determining mode", source_available=True)
    monkeypatch.setattr(node, "_pre_exec_stream", lambda ctx: None)
    monkeypatch.setattr(node, "write_custom_stream", lambda ev: None)
    state = KleaAgentState(
        query="q",
        mode=Mode(requested="scientific", resolved="general", general_locked=True),
    )

    result = await node.execute(state)

    mode = result["mode"]
    assert mode.resolved == "general"
    assert mode.assurance == "unverified"
    assert mode.note == MODE_UPGRADE_REFUSED_MESSAGE
    assert mode.general_locked is True
