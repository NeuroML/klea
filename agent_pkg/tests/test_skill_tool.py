#!/usr/bin/env python3
"""
Tests for the agent-local skill activation tool (ADR-0063).

File: tests/test_skill_tool.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import pytest
from klea_agent.schemas import Discovery
from klea_agent.skill_tool import (
    SKILL_TOOL_DOMAIN,
    SKILL_TOOL_NAME,
    activate_skill,
    add_skill_item,
    register_agent_tools,
)
from klea_utils.skills.discovery import discover_skills
from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.models import OMISSION_MARKER

SKILL_NAME = "demo-skill"


def _write_skill(root, name: str = SKILL_NAME, body: str = "Body text.\n") -> None:
    """Write a minimal SKILL.md for *name* under *root*."""
    skill_dir = root / ".agents" / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {name} used by tests.\n---\n\n{body}",
        encoding="utf-8",
    )


def _catalog(tmp_path):
    """Discover the skills written under *tmp_path*."""
    return discover_skills(project_root=str(tmp_path))


def test_register_agent_tools_describes_the_tool():
    """The tool is registered read-only, non-destructive and server-less."""
    tools_info = {}

    register_agent_tools(tools_info)

    info = tools_info[SKILL_TOOL_DOMAIN][SKILL_TOOL_NAME]
    assert info.read_only is True
    assert info.destructive is False
    assert info.server is None


def test_add_skill_item_appends_one_skill_item(tmp_path):
    """A first activation appends exactly one skill-tagged item."""
    _write_skill(tmp_path)
    discovery = Discovery()

    item = add_skill_item(discovery, SKILL_NAME, catalog=_catalog(tmp_path))

    assert item.origin == "skill"
    assert item.source == SKILL_NAME
    assert "Body text." in item.content
    assert len(discovery.items) == 1
    assert discovery.items[0] is item


def test_add_skill_item_is_idempotent(tmp_path):
    """A second activation returns the same item and does not duplicate it."""
    _write_skill(tmp_path)
    discovery = Discovery()
    catalog = _catalog(tmp_path)

    first = add_skill_item(discovery, SKILL_NAME, catalog=catalog)
    second = add_skill_item(discovery, SKILL_NAME, catalog=catalog)

    assert second is first
    assert len(discovery.items) == 1


def test_add_skill_item_enforces_the_loaded_cap(tmp_path):
    """Loading past ``max_loaded`` raises instead of growing the session."""
    _write_skill(tmp_path, "skill-one")
    _write_skill(tmp_path, "skill-two")
    discovery = Discovery()
    catalog = _catalog(tmp_path)
    add_skill_item(discovery, "skill-one", catalog=catalog, max_loaded=1)

    with pytest.raises(SkillValidationError) as excinfo:
        add_skill_item(discovery, "skill-two", catalog=catalog, max_loaded=1)

    assert "of at most" in str(excinfo.value)
    assert len(discovery.items) == 1


def test_activate_skill_returns_the_body(tmp_path):
    """A known name resolves to its bounded body."""
    _write_skill(tmp_path)

    item = activate_skill(SKILL_NAME, catalog=_catalog(tmp_path))

    assert item.origin == "skill"
    assert "Body text." in item.content


def test_activate_skill_truncates_to_the_body_char_limit(tmp_path):
    """An over-long body is cut and marked with the omission marker."""
    _write_skill(tmp_path, body=("x" * 500) + "\n")

    item = activate_skill(SKILL_NAME, catalog=_catalog(tmp_path), body_char_limit=40)

    assert OMISSION_MARKER in item.content
    assert len(item.content) < 500


def test_activate_skill_unknown_name_raises(tmp_path):
    """An unknown name raises with the requested name in the message."""
    _write_skill(tmp_path)

    with pytest.raises(SkillValidationError) as excinfo:
        activate_skill("nope", catalog=_catalog(tmp_path))

    assert "nope" in str(excinfo.value)


# Access gating and disclosure of the agent-local skill tool (ADR-0063).  The
# activation dispatch (``KleaAgent._run_tools_with_skills``) is driven through
# the agent's full graph state and the inherited tool-round bookkeeping, so it
# is not exercised here; these tests pin the disclosure and permission rules.


def _skill_tools_info():
    """Return a ``tools_info`` mapping with the skill tool and a bare tool."""
    from klea_agent.skill_tool import SKILL_TOOL_INFO, SKILL_TOOL_NAME
    from klea_utils.mcp.schemas import ToolInfo

    return {"code": {SKILL_TOOL_NAME: SKILL_TOOL_INFO, "bare": ToolInfo()}}


def test_skill_tool_survives_the_read_only_filter() -> None:
    """The read-only, server-less skill tool is disclosed at ``read_only``."""
    from klea_agent.skill_tool import SKILL_TOOL_NAME
    from klea_utils.mcp.access import filter_tools_info

    filtered = filter_tools_info(_skill_tools_info(), "read_only")

    assert SKILL_TOOL_NAME in filtered["code"]
    assert "bare" not in filtered["code"]


def test_skill_tool_and_unannotated_tool_survive_full_access() -> None:
    """``full`` access keeps both the skill tool and an unannotated tool."""
    from klea_agent.skill_tool import SKILL_TOOL_NAME
    from klea_utils.mcp.access import filter_tools_info

    filtered = filter_tools_info(_skill_tools_info(), "full")

    assert SKILL_TOOL_NAME in filtered["code"]
    assert "bare" in filtered["code"]


def test_skill_tool_has_no_mcp_server_to_disable() -> None:
    """The skill tool belongs to no MCP server, so it can never be disabled."""
    from klea_agent.skill_tool import SKILL_TOOL_INFO, SKILL_TOOL_NAME
    from klea_utils.mcp.access import check_server_enabled

    assert SKILL_TOOL_INFO.server is None
    assert (
        check_server_enabled(SKILL_TOOL_NAME, SKILL_TOOL_INFO.server, ["bundled"])
        is None
    )


def test_skill_tool_is_permitted_at_read_only_access() -> None:
    """Read-only, non-destructive and server-less: permitted, no message."""
    from klea_agent.skill_tool import SKILL_TOOL_INFO, SKILL_TOOL_NAME
    from klea_utils.mcp.access import check_tool_access

    message = check_tool_access(
        SKILL_TOOL_NAME,
        SKILL_TOOL_INFO.read_only,
        SKILL_TOOL_INFO.destructive,
        "read_only",
    )

    assert message is None


def test_unannotated_tool_is_refused_at_read_only_access() -> None:
    """An unannotated tool is refused with a message, not an exception."""
    from klea_utils.mcp.access import check_tool_access
    from klea_utils.mcp.schemas import ToolInfo

    bare = ToolInfo()
    message = check_tool_access("bare", bare.read_only, bare.destructive, "read_only")

    assert message is not None
    assert "not available with read-only access" in message
