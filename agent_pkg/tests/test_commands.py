#!/usr/bin/env python3
"""
Tests for the agent session-command catalogue and command node (ADR-0047).

File: tests/test_commands.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur at gmail DOT com>
"""

import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from klea_agent.commands import (
    _INIT_PROMPT,
    build_agent_commands,
    format_mcp_servers,
    group_tools_by_server,
    plan_markdown,
    plan_mermaid,
)
from klea_agent.klea_agent import KleaAgent
from klea_agent.schemas import Discovery, DiscoveryItem, KleaAgentState
from klea_utils.commands.common import Command, CommandRegistry, Subcommand
from klea_utils.commands.graph import (
    GraphCommandResult,
    command_query_router,
    command_route_router,
)
from klea_utils.llm import LLMModel
from klea_utils.nodes.command import CommandNode
from langchain_core.messages import HumanMessage

logger = logging.getLogger(__name__)


def _skills_state(
    query: str, items: list[DiscoveryItem] | None = None
) -> KleaAgentState:
    """Return an agent state carrying *items* as its session discovery."""
    state = _state(query)
    if items is not None:
        state.discovery_persistent = Discovery(items=items)
    return state


def _skill_item(name: str = "my-skill") -> DiscoveryItem:
    """Return a loaded-skill discovery item (source is the skill name)."""
    return DiscoveryItem(source=name, content=f"body of {name}", origin="skill")


class TestPlanTargetAbsoluteArguments:
    """``_plan_target`` must not re-anchor an absolute argument (ADR-0047).

    Regression: the host-flavour ``Path.is_absolute`` check reported a
    drive-rooted argument as relative on POSIX (and a POSIX-absolute one as
    relative on Windows), so the target was rewritten under the session
    project root instead of staying where the user asked.
    """

    def test_drive_rooted_argument_not_joined_under_project_root(self, tmp_path):
        from klea_agent.commands import _plan_target

        state = _state("/plan save C:/runs/out.md")
        state.project_root = str(tmp_path)

        target = _plan_target(state=state, arg="C:/runs/out.md", verb="save")

        assert target == Path("C:/runs/out.md")
        assert str(tmp_path) not in str(target)

    def test_posix_absolute_argument_stays_absolute(self, tmp_path):
        from klea_agent.commands import _plan_target

        state = _state("/plan save /runs/out.md")
        state.project_root = str(tmp_path)

        target = _plan_target(state=state, arg="/runs/out.md", verb="save")

        assert target == Path("/runs/out.md")
        assert str(tmp_path) not in str(target)


class TestCwdAbsoluteArguments:
    """``/cwd`` must not re-anchor an absolute argument (ADR-0047).

    Regression: the host-flavour ``Path.is_absolute`` check joined a
    drive-rooted argument (on POSIX) or a POSIX-absolute argument (on Windows)
    onto the session project root, so the reply named a bogus
    project-root-joined "Not a directory" path.
    """

    def test_drive_rooted_argument_not_joined_under_project_root(self, tmp_path):
        from klea_agent.commands import _handle_cwd

        state = _state("/cwd C:/nonexistent-klea-cwd-target")
        state.project_root = str(tmp_path)

        result = _handle_cwd(
            parsed=cast(Any, SimpleNamespace(args=["C:/nonexistent-klea-cwd-target"])),
            state=state,
        )

        assert str(tmp_path) not in result.message
        assert "Not a directory" in result.message

    def test_posix_absolute_argument_not_joined_under_project_root(self, tmp_path):
        from klea_agent.commands import _handle_cwd

        state = _state("/cwd /nonexistent-klea-cwd-target")
        state.project_root = str(tmp_path)

        result = _handle_cwd(
            parsed=cast(Any, SimpleNamespace(args=["/nonexistent-klea-cwd-target"])),
            state=state,
        )

        assert str(tmp_path) not in result.message
        assert "Not a directory" in result.message


class TestSkillsHandler:
    """``/skills`` lists, loads, unloads and clears session skills (ADR-0063)."""

    def test_skills_is_a_registered_server_command(self):
        registry, handlers = build_agent_commands(source_available=False)
        skills = registry.get("skills")
        assert skills is not None
        assert skills.side == "server"
        assert skills.implemented is True
        assert "skills" in handlers
        verbs = {sub.name for sub in skills.subcommands}
        assert {"list", "load", "unload", "clear"} <= verbs

    async def test_bare_lists_loaded_skill_names(self):
        node = _agent_node([])
        updates = await node.execute(_skills_state("/skills", [_skill_item()]))
        assert "my-skill" in updates["message_for_user"]

    async def test_list_verb_reports_loaded_skill_names(self):
        node = _agent_node([])
        updates = await node.execute(_skills_state("/skills list", [_skill_item()]))
        assert "my-skill" in updates["message_for_user"]

    async def test_skills_list_is_ephemeral(self):
        node = _agent_node([])
        updates = await node.execute(_skills_state("/skills", [_skill_item()]))
        assert updates["messages"] == []

    async def test_unknown_name_reports_the_name(self):
        node = _agent_node([])
        updates = await node.execute(_skills_state("/skills load nope"))
        assert "nope" in updates["message_for_user"]

    async def test_unload_not_loaded_is_a_message_not_an_error(self):
        node = _agent_node([])
        updates = await node.execute(
            _skills_state("/skills unload nope", [_skill_item()])
        )
        assert "nope" in updates["message_for_user"]

    async def test_clear_drops_skill_items_and_keeps_instructions(self):
        node = _agent_node([])
        state = _skills_state(
            "/skills clear",
            [
                DiscoveryItem(source="AGENTS.md", content="rules"),
                _skill_item(),
            ],
        )
        updates = await node.execute(state)
        sources = [item.source for item in updates["discovery_persistent"].items]
        assert "my-skill" not in sources
        assert "AGENTS.md" in sources

    async def test_cwd_keeps_a_loaded_skill_item(self, tmp_path):
        target = tmp_path / "proj"
        target.mkdir()
        node = _agent_node([])
        state = _skills_state(f"/cwd {target}", [_skill_item()])
        updates = await node.execute(state)
        assert updates["project_root"] == str(target)
        sources = [item.source for item in updates["discovery_persistent"].items]
        assert "my-skill" in sources

    async def test_skills_load_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        skills_dir = tmp_path / ".agents" / "skills"
        skill_dir = skills_dir / "my-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: A test skill\n---\n\nSkill body text.\n",
            encoding="utf-8",
        )
        for env_var in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "HOME"):
            env_dir = tmp_path / env_var.lower()
            env_dir.mkdir()
            monkeypatch.setenv(env_var, str(env_dir))
        monkeypatch.setenv("AGENT_SKILLS_PATH", str(skills_dir))
        node = _agent_node([])
        state = _skills_state("/skills load my-skill", [])
        state.project_root = str(tmp_path)
        updates = await node.execute(state)
        items = updates["discovery_persistent"].items
        loaded = [
            item
            for item in items
            if item.origin == "skill" and item.source == "my-skill"
        ]
        assert len(loaded) == 1
        assert "Skill body text." in loaded[0].content

    async def test_skills_load_already_loaded(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        skills_dir = tmp_path / ".agents" / "skills"
        skill_dir = skills_dir / "my-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\nname: my-skill\ndescription: A test skill\n---\n\nSkill body text.\n",
            encoding="utf-8",
        )
        for env_var in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "HOME"):
            env_dir = tmp_path / env_var.lower()
            env_dir.mkdir()
            monkeypatch.setenv(env_var, str(env_dir))
        monkeypatch.setenv("AGENT_SKILLS_PATH", str(skills_dir))
        node = _agent_node([])
        state = _skills_state("/skills load my-skill", [_skill_item()])
        state.project_root = str(tmp_path)
        updates = await node.execute(state)
        assert "is already loaded." in updates["message_for_user"]

    async def test_skills_load_cap_reached(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        skills_dir = tmp_path / ".agents" / "skills"
        skill_dir = skills_dir / "second-skill"
        skill_dir.mkdir(parents=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: second-skill\n"
            "description: Another skill\n"
            "---\n"
            "\n"
            "Second skill body.\n",
            encoding="utf-8",
        )
        for env_var in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "HOME"):
            env_dir = tmp_path / env_var.lower()
            env_dir.mkdir()
            monkeypatch.setenv(env_var, str(env_dir))
        monkeypatch.setenv("AGENT_SKILLS_PATH", str(skills_dir))
        registry, handlers = build_agent_commands(
            source_available=False, skills_max_loaded=1
        )
        cap_node = CommandNode(
            logging.getLogger(__name__),
            "Running command",
            registry=registry,
            handlers=handlers,
        )
        cast(Any, cap_node).write_custom_stream = lambda _event: None
        state = _skills_state("/skills load second-skill", [_skill_item()])
        state.project_root = str(tmp_path)
        updates = await cap_node.execute(state)
        assert "of at most" in updates["message_for_user"]

    async def test_skills_unload_success(self) -> None:
        node = _agent_node([])
        state = _skills_state("/skills unload my-skill", [_skill_item()])
        updates = await node.execute(state)
        sources = [item.source for item in updates["discovery_persistent"].items]
        assert "my-skill" not in sources
        assert updates["message_for_user"].startswith("Unloaded skill '")

    async def test_skills_clear_reports_count(self) -> None:
        node = _agent_node([])
        state = _skills_state("/skills clear", [_skill_item(), _skill_item()])
        updates = await node.execute(state)
        assert updates["message_for_user"] == "Removed 2 loaded skills."

    async def test_skills_load_usage_without_name(self) -> None:
        node = _agent_node([])
        state = _skills_state("/skills load", [])
        updates = await node.execute(state)
        assert updates["message_for_user"].startswith("Usage: /skills load")


def _state(query: str) -> KleaAgentState:
    """Return a minimal agent state with *query* as the only history entry."""
    return KleaAgentState(query=query, messages=[HumanMessage(content=query)])


def _agent_node(
    events: list,
    *,
    source_available: bool = False,
    mcp_servers: list[str] | None = None,
    mcp_tools: list[str] | None = None,
) -> CommandNode:
    """Return an agent CommandNode capturing emitted stream events."""
    registry, handlers = build_agent_commands(
        source_available=source_available,
        mcp_servers=mcp_servers or (),
        mcp_tools=mcp_tools or (),
    )
    node = CommandNode(logger, "Running command", registry=registry, handlers=handlers)
    cast(Any, node).write_custom_stream = events.append
    return node


class TestCatalogue:
    def test_mode_is_implemented_and_server_side(self):
        registry, handlers = build_agent_commands(source_available=False)
        mode = registry.get("mode")
        assert mode is not None
        assert mode.side == "server"
        assert mode.klass == "session-state"
        assert mode.implemented is True
        assert "mode" in handlers

    def test_access_is_implemented_and_server_side(self):
        registry, handlers = build_agent_commands(source_available=False)
        access = registry.get("access")
        assert access is not None
        assert access.side == "server"
        assert access.klass == "session-state"
        assert access.implemented is True
        assert "access" in handlers

    def test_client_commands_are_not_in_the_graph_catalogue(self):
        # The backend cannot know client-side commands (that would be a
        # circular dependency); the frontends own them and handle them locally.
        registry, _ = build_agent_commands(source_available=False)
        assert registry.get("help") is None
        assert registry.get("model") is None

    def test_runlocal_is_omitted(self):
        registry, _ = build_agent_commands(source_available=False)
        assert registry.get("runlocal") is None

    def test_compact_is_registered_when_memory_is_on(self):
        registry, handlers = build_agent_commands(source_available=False, memory=True)
        compact = registry.get("compact")
        assert compact is not None
        assert compact.side == "server"
        assert compact.klass == "workflow"
        assert compact.persists == "checkpoint"
        assert compact.implemented is True
        assert "compact" in handlers

    def test_compact_is_not_registered_when_memory_is_off(self):
        registry, handlers = build_agent_commands(source_available=False, memory=False)
        assert registry.get("compact") is None
        assert "compact" not in handlers

    def test_init_is_implemented(self):
        registry, handlers = build_agent_commands(source_available=False)
        init = registry.get("init")
        assert init is not None
        assert init.side == "server"
        assert init.klass == "workflow"
        assert init.persists == "message"
        assert init.implemented is True
        assert "init" in handlers

    def test_cwd_is_implemented_and_server_side(self):
        registry, handlers = build_agent_commands(source_available=False)
        cwd = registry.get("cwd")
        assert cwd is not None
        assert cwd.side == "server"
        assert cwd.klass == "session-state"
        assert cwd.implemented is True
        assert "cwd" in handlers

    def test_paths_is_implemented_with_verbs(self):
        registry, handlers = build_agent_commands(source_available=False)
        paths = registry.get("paths")
        assert paths is not None
        assert paths.side == "server"
        assert paths.klass == "session-state"
        assert paths.implemented is True
        assert [sub.name for sub in paths.subcommands] == ["list", "add", "remove"]
        assert "paths" in handlers

    def test_mcp_is_implemented_with_list_verb(self):
        registry, handlers = build_agent_commands(source_available=False)
        mcp = registry.get("mcp")
        assert mcp is not None
        assert mcp.side == "server"
        assert mcp.klass == "session-state"
        assert mcp.persists == "checkpoint"
        assert mcp.implemented is True
        assert [sub.name for sub in mcp.subcommands] == ["list", "enable", "disable"]
        assert "mcp" in handlers


class TestDisabledCommands:
    def test_disabled_command_is_not_registered(self):
        registry, handlers = build_agent_commands(
            source_available=False, disabled=["mode"]
        )
        assert registry.get("mode") is None
        assert "mode" not in handlers

    def test_disabled_is_case_insensitive_and_trimmed(self):
        registry, _ = build_agent_commands(source_available=False, disabled=["  MODE "])
        assert registry.get("mode") is None

    def test_other_commands_are_unaffected(self):
        registry, _ = build_agent_commands(source_available=False, disabled=["mode"])
        # A server stub (not yet implemented) is still registered.
        assert registry.get("access") is not None

    def test_disabled_mcp_is_not_registered(self):
        registry, handlers = build_agent_commands(
            source_available=False, disabled=["mcp"]
        )
        assert registry.get("mcp") is None
        assert "mcp" not in handlers


class TestModeHandler:
    async def test_set_general(self):
        events: list = []
        node = _agent_node(events)
        updates = await node.execute(_state("/mode general"))
        assert updates["message_for_user"] == "Operating mode set to general."
        assert updates["mode"].resolved == "general"
        # Ephemeral: the command turn is dropped from the message history.
        assert updates["messages"] == []
        assert any(e.get("type") == "inspect" for e in events)

    async def test_scientific_without_source_is_not_silently_downgraded(self):
        node = _agent_node([])
        updates = await node.execute(_state("/mode scientific"))
        assert updates["mode"].resolved == "general"
        assert "curated knowledge source" in updates["message_for_user"]

    async def test_report_current(self):
        node = _agent_node([])
        updates = await node.execute(_state("/mode"))
        assert "Operating mode: general" in updates["message_for_user"]

    async def test_unknown_mode(self):
        node = _agent_node([])
        updates = await node.execute(_state("/mode bogus"))
        assert "Unknown mode" in updates["message_for_user"]


class TestAccessHandler:
    async def test_set_read_only(self):
        events: list = []
        node = _agent_node(events)
        updates = await node.execute(_state("/access read_only"))
        assert updates["access_level"] == "read_only"
        assert "read_only" in updates["message_for_user"]
        # Ephemeral: the command turn is dropped from the message history.
        assert updates["messages"] == []
        assert any(e.get("type") == "inspect" for e in events)

    async def test_set_full(self):
        node = _agent_node([])
        updates = await node.execute(_state("/access full"))
        assert updates["access_level"] == "full"

    async def test_report_current(self):
        node = _agent_node([])
        updates = await node.execute(_state("/access"))
        assert "Tool access level" in updates["message_for_user"]

    async def test_unknown_level(self):
        node = _agent_node([])
        updates = await node.execute(_state("/access bogus"))
        assert "Unknown access level" in updates["message_for_user"]
        assert "access_level" not in updates


class TestMcpHelpers:
    def test_group_single_server_keeps_all_tools(self):
        grouped = group_tools_by_server(["bundled"], ["read_file", "write_file"])
        assert grouped == {"bundled": ["read_file", "write_file"]}

    def test_group_multi_server_uses_prefix(self):
        grouped = group_tools_by_server(
            ["bundled", "NeuroML"],
            ["bundled_read_file", "NeuroML_list_models", "orphan"],
        )
        assert grouped == {
            "bundled": ["bundled_read_file"],
            "NeuroML": ["NeuroML_list_models"],
        }

    def test_format_empty(self):
        assert format_mcp_servers([], {}) == "No MCP servers configured."

    def test_format_marks_disabled_servers(self):
        message = format_mcp_servers(
            ["bundled", "nml"],
            {"bundled": ["bundled_read"], "nml": ["nml_list"]},
            ["nml"],
        )
        assert "\n`bundled`:\n" in message
        assert "\n`nml` (disabled):\n" in message

    def test_format_with_tools_and_empty_server(self):
        message = format_mcp_servers(
            ["bundled", "empty"],
            {"bundled": ["read_file"], "empty": []},
        )
        assert message == (
            "MCP servers (2):\n"
            "\n"
            "`bundled`:\n"
            "\n"
            "- `read_file`\n"
            "\n"
            "`empty`:\n"
            "\n"
            "- (no tools)"
        )

    def test_format_renders_as_a_markdown_list(self):
        """The web chat renders the reply as Markdown: names stay intact."""
        markdown2 = pytest.importorskip("markdown2")
        message = format_mcp_servers(
            ["bundled", "my_srv"],
            {"bundled": ["download_file", "edit_file"], "my_srv": ["run_command"]},
        )
        html = markdown2.markdown(message)
        # A ``_`` pair across two names must not turn into emphasis.
        assert "<em>" not in html
        assert "<li><code>download_file</code></li>" in html
        assert "<li><code>edit_file</code></li>" in html
        assert "<p><code>my_srv</code>:</p>" in html
        assert html.count("<ul>") == 2


class TestMcpHandler:
    async def test_bare_lists_when_empty(self):
        node = _agent_node([])
        updates = await node.execute(_state("/mcp"))
        assert updates["message_for_user"] == "No MCP servers configured."
        assert updates["messages"] == []

    async def test_list_verb_shows_servers_and_tools(self):
        events: list = []
        node = _agent_node(
            events,
            mcp_servers=["bundled"],
            mcp_tools=["read_file", "write_file"],
        )
        updates = await node.execute(_state("/mcp list"))
        message = updates["message_for_user"]
        assert "MCP servers (1):" in message
        assert "`bundled`:" in message
        assert "- `read_file`" in message
        assert "- `write_file`" in message
        assert any(e.get("type") == "inspect" for e in events)

    async def test_multi_server_grouping(self):
        node = _agent_node(
            [],
            mcp_servers=["bundled", "NeuroML"],
            mcp_tools=["bundled_read_file", "NeuroML_list_models"],
        )
        updates = await node.execute(_state("/mcp"))
        message = updates["message_for_user"]
        assert "- `bundled_read_file`" in message
        assert "- `NeuroML_list_models`" in message

    async def test_unknown_verb(self):
        node = _agent_node([])
        updates = await node.execute(_state("/mcp bogus"))
        assert "Unknown subcommand" in updates["message_for_user"]
        assert "list" in updates["message_for_user"]


class TestMcpEnableDisable:
    """``/mcp enable|disable <server>`` toggles a server for the chat (#226)."""

    @staticmethod
    def _node(events: list | None = None) -> CommandNode:
        return _agent_node(
            events if events is not None else [],
            mcp_servers=["bundled", "NeuroML"],
            mcp_tools=["bundled_read_file", "NeuroML_list_models"],
        )

    @staticmethod
    def _state_with(query: str, disabled: list[str]) -> KleaAgentState:
        state = _state(query)
        state.disabled_mcp_servers = disabled
        return state

    async def test_disable_writes_the_server(self):
        events: list = []
        updates = await self._node(events).execute(_state("/mcp disable NeuroML"))
        assert updates["disabled_mcp_servers"] == ["NeuroML"]
        assert "'NeuroML' disabled for this chat" in updates["message_for_user"]
        # Ephemeral: the command turn is dropped from the message history.
        assert updates["messages"] == []
        assert any(e.get("type") == "inspect" for e in events)

    async def test_server_name_is_case_insensitive(self):
        updates = await self._node().execute(_state("/mcp disable neuroml"))
        assert updates["disabled_mcp_servers"] == ["NeuroML"]

    async def test_disable_keeps_configured_order(self):
        updates = await self._node().execute(
            self._state_with("/mcp disable bundled", ["NeuroML"])
        )
        assert updates["disabled_mcp_servers"] == ["bundled", "NeuroML"]
        assert "No MCP servers are enabled" in updates["message_for_user"]

    async def test_enable_removes_the_server(self):
        updates = await self._node().execute(
            self._state_with("/mcp enable NeuroML", ["NeuroML"])
        )
        assert updates["disabled_mcp_servers"] == []
        assert "'NeuroML' enabled for this chat" in updates["message_for_user"]

    async def test_already_disabled_changes_nothing(self):
        updates = await self._node().execute(
            self._state_with("/mcp disable NeuroML", ["NeuroML"])
        )
        assert "disabled_mcp_servers" not in updates
        assert "already disabled" in updates["message_for_user"]

    async def test_already_enabled_changes_nothing(self):
        updates = await self._node().execute(_state("/mcp enable NeuroML"))
        assert "disabled_mcp_servers" not in updates
        assert "already enabled" in updates["message_for_user"]

    async def test_unknown_server(self):
        updates = await self._node().execute(_state("/mcp disable nope"))
        assert "disabled_mcp_servers" not in updates
        message = updates["message_for_user"]
        assert "Unknown MCP server: nope" in message
        assert "bundled, NeuroML" in message

    async def test_missing_server_name(self):
        updates = await self._node().execute(_state("/mcp disable"))
        assert "disabled_mcp_servers" not in updates
        assert updates["message_for_user"] == "Usage: /mcp disable <server>"

    async def test_list_marks_disabled(self):
        updates = await self._node().execute(self._state_with("/mcp list", ["NeuroML"]))
        assert "\n`NeuroML` (disabled):\n" in updates["message_for_user"]
        assert "\n`bundled`:\n" in updates["message_for_user"]


class TestCwdHandler:
    async def test_report_default(self):
        node = _agent_node([])
        updates = await node.execute(_state("/cwd"))
        assert updates["message_for_user"].startswith("Project root:")

    # https://github.com/NeuroML/klea/issues/204
    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="shlex drops backslashes in Windows paths (#204)",
    )
    async def test_set_directory(self, tmp_path):
        target = tmp_path / "proj"
        target.mkdir()
        node = _agent_node([])
        updates = await node.execute(_state(f"/cwd {target}"))
        assert updates["project_root"] == str(target)
        assert "Project root set to" in updates["message_for_user"]

    async def test_not_a_directory(self, tmp_path):
        file = tmp_path / "f.txt"
        file.write_text("x")
        node = _agent_node([])
        updates = await node.execute(_state(f"/cwd {file}"))
        assert "Not a directory" in updates["message_for_user"]
        assert "project_root" not in updates

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="shlex drops backslashes in Windows paths (#204)",
    )
    async def test_set_directory_refreshes_discovery(self, tmp_path):
        """Setting the root loads that root's AGENTS.md immediately."""
        target = tmp_path / "proj"
        target.mkdir()
        (target / "AGENTS.md").write_text("proj rules")
        node = _agent_node([])
        updates = await node.execute(_state(f"/cwd {target}"))

        items = updates["discovery_persistent"].items
        assert [(i.source, i.content) for i in items] == [("AGENTS.md", "proj rules")]

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="shlex drops backslashes in Windows paths (#204)",
    )
    async def test_set_directory_clears_stale_discovery(self, tmp_path):
        """A new root with no instruction file drops the previous one."""
        target = tmp_path / "proj"
        target.mkdir()
        state = KleaAgentState(
            query=f"/cwd {target}",
            messages=[HumanMessage(content=f"/cwd {target}")],
            discovery_persistent=Discovery(
                items=[DiscoveryItem(source="AGENTS.md", content="old rules")]
            ),
        )
        node = _agent_node([])
        updates = await node.execute(state)

        assert updates["discovery_persistent"].items == []

    async def test_relative_resolves_against_current_root(self, tmp_path):
        base = tmp_path / "base"
        base.mkdir()
        sub = base / "sub"
        sub.mkdir()
        state = KleaAgentState(
            query="/cwd sub",
            messages=[HumanMessage(content="/cwd sub")],
            project_root=str(base),
        )
        node = _agent_node([])
        updates = await node.execute(state)
        assert updates["project_root"] == str(sub)


def _paths_state(
    tmp_path: Path,
    command: str,
    *,
    allowed_dirs: list[str] | None = None,
    allowed_files: list[str] | None = None,
) -> KleaAgentState:
    """Return a state with a session project root and optional approvals."""
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    state = KleaAgentState(
        query=command,
        messages=[HumanMessage(content=command)],
        project_root=str(root),
        allowed_dirs=list(allowed_dirs or []),
        allowed_files=list(allowed_files or []),
    )
    return state


class TestPathsCommand:
    async def test_list_empty(self, tmp_path):
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, "/paths list"))
        message = updates["message_for_user"]
        assert "Project root:" in message
        assert "Session-allowed directories:" in message
        assert "(none)" in message

    async def test_add_directory(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, f"/paths add {outside}"))
        assert updates["allowed_dirs"] == [str(outside)]
        assert "Allowed directory" in updates["message_for_user"]

    async def test_add_relative_directory(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, "/paths add ../outside"))
        assert updates["allowed_dirs"] == [str(outside)]

    async def test_add_rejects_file(self, tmp_path):
        file = tmp_path / "file.txt"
        file.write_text("x")
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, f"/paths add {file}"))
        assert "Not a directory" in updates["message_for_user"]
        assert "allowed_dirs" not in updates

    async def test_add_rejects_inside_project_root(self, tmp_path):
        root = tmp_path / "root"
        inside = root / "inside"
        inside.mkdir(parents=True, exist_ok=True)
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, f"/paths add {inside}"))
        assert "already inside the project root" in updates["message_for_user"]
        assert "allowed_dirs" not in updates

    async def test_add_reports_already_covered(self, tmp_path):
        outside = tmp_path / "outside"
        child = outside / "child"
        child.mkdir(parents=True)
        node = _agent_node([])
        updates = await node.execute(
            _paths_state(tmp_path, f"/paths add {child}", allowed_dirs=[str(outside)])
        )
        assert "already permitted by" in updates["message_for_user"]
        assert "allowed_dirs" not in updates

    async def test_remove_directory(self, tmp_path):
        outside = tmp_path / "outside"
        outside.mkdir()
        node = _agent_node([])
        updates = await node.execute(
            _paths_state(
                tmp_path, f"/paths remove {outside}", allowed_dirs=[str(outside)]
            )
        )
        assert updates["allowed_dirs"] == []
        assert "Revoked" in updates["message_for_user"]

    async def test_remove_sensitive_file(self, tmp_path):
        env = tmp_path / "root" / ".env"
        env.parent.mkdir(exist_ok=True)
        env.write_text("K=1")
        node = _agent_node([])
        updates = await node.execute(
            _paths_state(tmp_path, f"/paths remove {env}", allowed_files=[str(env)])
        )
        assert updates["allowed_files"] == []

    async def test_remove_project_root_is_refused(self, tmp_path):
        node = _agent_node([])
        updates = await node.execute(_paths_state(tmp_path, "/paths remove ."))
        assert "changed with /cwd" in updates["message_for_user"]

    async def test_remove_reports_parent_coverage(self, tmp_path):
        outside = tmp_path / "outside"
        child = outside / "child"
        child.mkdir(parents=True)
        node = _agent_node([])
        updates = await node.execute(
            _paths_state(
                tmp_path, f"/paths remove {child}", allowed_dirs=[str(outside)]
            )
        )
        assert "covered by the directory approval" in updates["message_for_user"]
        assert "allowed_dirs" not in updates

    async def test_remove_missing(self, tmp_path):
        node = _agent_node([])
        updates = await node.execute(
            _paths_state(tmp_path, f"/paths remove {tmp_path / 'missing'}")
        )
        assert "Not a session-permitted path" in updates["message_for_user"]

    async def test_editor_saves_values(self, tmp_path, monkeypatch):
        outside = tmp_path / "outside"
        outside.mkdir()
        node = _agent_node([])
        monkeypatch.setattr(
            "klea_agent.commands.edit_state_fields",
            lambda **_kwargs: {"allowed_dirs": [str(outside)], "allowed_files": []},
        )
        updates = await node.execute(_paths_state(tmp_path, "/paths"))
        assert updates["allowed_dirs"] == [str(outside)]
        assert "allowed_files" not in updates
        assert "Updated permitted paths" in updates["message_for_user"]

    async def test_editor_cancel_makes_no_changes(self, tmp_path, monkeypatch):
        node = _agent_node([])
        monkeypatch.setattr(
            "klea_agent.commands.edit_state_fields", lambda **_kwargs: None
        )
        updates = await node.execute(_paths_state(tmp_path, "/paths"))
        assert "allowed_dirs" not in updates
        assert "allowed_files" not in updates
        assert "No changes made" in updates["message_for_user"]

    async def test_editor_ignores_invalid_directories(self, tmp_path, monkeypatch):
        outside = tmp_path / "outside"
        outside.mkdir()
        node = _agent_node([])
        monkeypatch.setattr(
            "klea_agent.commands.edit_state_fields",
            lambda **_kwargs: {
                "allowed_dirs": [str(tmp_path / "missing"), str(outside)],
                "allowed_files": [],
            },
        )
        updates = await node.execute(_paths_state(tmp_path, "/paths"))
        assert updates["allowed_dirs"] == [str(outside)]
        assert "Ignored:" in updates["message_for_user"]

    async def test_editor_sensitive_files_are_remove_only(self, tmp_path, monkeypatch):
        first = tmp_path / "root" / ".env"
        second = tmp_path / "root" / ".key"
        first.parent.mkdir(exist_ok=True)
        first.write_text("K=1")
        second.write_text("K=2")
        new_file = tmp_path / "root" / ".new"
        new_file.write_text("K=3")
        node = _agent_node([])
        monkeypatch.setattr(
            "klea_agent.commands.edit_state_fields",
            lambda **_kwargs: {
                "allowed_dirs": [],
                "allowed_files": [str(first), str(new_file)],
            },
        )
        updates = await node.execute(
            _paths_state(
                tmp_path,
                "/paths",
                allowed_files=[str(first), str(second)],
            )
        )
        assert updates["allowed_files"] == [str(first)]


class TestNodeBehaviour:
    async def test_stub_replies_not_implemented(self):
        node = _agent_node([])
        updates = await node.execute(_state("/file /tmp/x"))
        assert "not implemented" in updates["message_for_user"]

    async def test_unknown_command_rejected(self):
        node = _agent_node([])
        updates = await node.execute(_state("/nope"))
        assert "Unknown command" in updates["message_for_user"]
        # The command turn is dropped from the message history.
        assert updates["messages"] == []

    async def test_client_command_is_unknown_to_the_graph(self):
        # A client-side command is not in the graph catalogue, so the graph
        # treats it as unknown (the frontend intercepts it before this point).
        node = _agent_node([])
        updates = await node.execute(_state("/help"))
        assert "Unknown command" in updates["message_for_user"]

    async def test_reject_emits_no_inspect(self):
        events: list = []
        node = _agent_node(events)
        await node.execute(_state("/nope"))
        assert not any(e.get("type") == "inspect" for e in events)

    async def test_inspect_event_names_the_command(self):
        events: list = []
        node = _agent_node(events)
        await node.execute(_state("/mode general"))
        inspect = next(e for e in events if e.get("type") == "inspect")
        assert inspect["data"]["heading"] == "/mode"

    async def test_message_persisting_command_keeps_the_turn(self):
        registry = CommandRegistry()
        registry.register(
            Command(
                name="keep",
                summary="keep it",
                side="server",
                persists="message",
            )
        )
        node = CommandNode(
            logger,
            "Running command",
            registry=registry,
            handlers={"keep": lambda _s, _p: GraphCommandResult(message="kept")},
        )
        cast(Any, node).write_custom_stream = lambda _event: None
        updates = await node.execute(_state("/keep"))
        assert updates["message_for_user"] == "kept"
        # A ``persists: message`` command does not strip the turn.
        assert "messages" not in updates

    async def test_async_handler_is_awaited(self):
        # A workflow command may await an LLM/tool call (e.g. ``/compact``).
        registry = CommandRegistry()
        registry.register(
            Command(
                name="compact", summary="compact", side="server", persists="checkpoint"
            )
        )

        async def handler(_state, _parsed):
            return GraphCommandResult(message="awaited")

        node = CommandNode(
            logger,
            "Running command",
            registry=registry,
            handlers={"compact": handler},
        )
        cast(Any, node).write_custom_stream = lambda _event: None
        updates = await node.execute(_state("/compact"))
        assert updates["message_for_user"] == "awaited"
        # Ephemeral: the command turn is dropped from the message history.
        assert updates["messages"] == []

    async def test_server_command_resolves_the_verb(self):
        registry = CommandRegistry()
        registry.register(
            Command(
                name="sess",
                summary="sessions",
                side="server",
                subcommands=(
                    Subcommand(name="switch", summary="switch", arg_hint="<n>"),
                ),
            )
        )
        seen: dict[str, Any] = {}

        def handler(_state, parsed):
            seen["verb"] = parsed.verb
            seen["args"] = parsed.args
            return GraphCommandResult(message="ok")

        node = CommandNode(
            logger, "Running command", registry=registry, handlers={"sess": handler}
        )
        cast(Any, node).write_custom_stream = lambda _event: None
        updates = await node.execute(_state("/sess switch 2"))
        assert updates["message_for_user"] == "ok"
        assert seen["verb"] == "switch"
        assert seen["args"] == ["2"]

    async def test_server_command_unknown_verb_is_rejected(self):
        registry = CommandRegistry()
        registry.register(
            Command(
                name="sess",
                summary="sessions",
                side="server",
                subcommands=(Subcommand(name="switch", summary="switch"),),
            )
        )
        node = CommandNode(
            logger,
            "Running command",
            registry=registry,
            handlers={"sess": lambda _s, _p: GraphCommandResult(message="ok")},
        )
        cast(Any, node).write_custom_stream = lambda _event: None
        updates = await node.execute(_state("/sess bogus"))
        assert "Unknown subcommand" in updates["message_for_user"]

    async def test_terminal_command_writes_an_empty_route(self):
        # A command with no handoff leaves ``command_route`` empty (-> END).
        node = _agent_node([])
        updates = await node.execute(_state("/mode general"))
        assert updates["command_route"] == ""

    async def test_handler_route_is_written_to_command_route(self):
        # A workflow command hands off via ``GraphCommandResult.route``.
        registry = CommandRegistry()
        registry.register(
            Command(
                name="compact", summary="compact", side="server", persists="checkpoint"
            )
        )
        node = CommandNode(
            logger,
            "Running command",
            registry=registry,
            handlers={
                "compact": lambda _s, _p: GraphCommandResult(
                    message="ok", route="compact"
                )
            },
        )
        cast(Any, node).write_custom_stream = lambda _event: None
        updates = await node.execute(_state("/compact"))
        assert updates["command_route"] == "compact"


class TestCommandRouteRouter:
    def test_terminal_route_is_empty(self):
        assert command_route_router(_state("x")) == ""

    def test_route_is_returned(self):
        state = _state("x")
        state.command_route = "compact"
        assert command_route_router(state) == "compact"


class TestCompactCommand:
    async def test_compact_hands_off_to_the_compaction_node(self):
        # ``/compact`` is a handoff command: it routes to the compaction node
        # and sets a neutral fallback message the node overwrites on success.
        node = _agent_node([])
        updates = await node.execute(_state("/compact"))
        assert updates["command_route"] == "compact"
        assert updates["message_for_user"] == "Nothing to compact yet."
        # ``persists=checkpoint``: the command turn is dropped from history.
        assert updates["messages"] == []


class TestInitCommand:
    async def test_init_hands_off_to_the_normal_path_with_the_prompt(self):
        # ``/init`` rejoins the normal path with a synthesised query; the
        # trailing ``/init`` turn is replaced by the prompt.
        node = _agent_node([])
        updates = await node.execute(_state("/init"))
        assert updates["command_route"] == "init"
        assert updates["query"] == _INIT_PROMPT
        assert [m.content for m in updates["messages"]] == [_INIT_PROMPT]


def _plan() -> Any:
    """Return a two-step plan, the second step depending on the first."""
    return SimpleNamespace(
        status="in_progress",
        plan_version=1,
        step_list=[
            SimpleNamespace(
                step_number=1,
                summary="Collect the inputs",
                kind="tool",
                status="done",
                success_criteria="Inputs are listed",
                depends_on=[],
                needs_input=[],
            ),
            SimpleNamespace(
                step_number=2,
                summary=(
                    "Write the report and verify it against the collected "
                    "inputs before handing it over"
                ),
                kind="tool",
                status="pending",
                success_criteria="The report exists",
                depends_on=[1],
                needs_input=[],
            ),
        ],
    )


def _goal() -> Any:
    """Return the goal that accompanies the sample plan."""
    return SimpleNamespace(goal="Ship the export")


def _plan_state(query: str) -> KleaAgentState:
    """Return a minimal state carrying the sample plan."""
    state = _state(query)
    cast(Any, state).plan = _plan()
    return state


class TestPlanExports:
    """The ``/plan`` exports render the plan as Markdown and as Mermaid."""

    def test_markdown_lists_every_step_and_its_criteria(self):
        markdown = plan_markdown(_plan(), exported_at="")
        assert "Step 1" in markdown
        assert "Step 2" in markdown
        assert "Collect the inputs" in markdown
        assert "Inputs are listed" in markdown
        assert "The report exists" in markdown

    def test_markdown_carries_the_goal(self):
        markdown = plan_markdown(_plan(), goal=_goal(), exported_at="")
        assert "Ship the export" in markdown

    def test_markdown_accepts_the_plan_history(self):
        markdown = plan_markdown(_plan(), history=[_plan()], exported_at="")
        assert "Collect the inputs" in markdown

    def test_markdown_reports_a_missing_plan(self):
        assert "(no steps)" in plan_markdown(None, exported_at="").lower()

    def test_mermaid_has_one_node_per_step(self):
        mermaid = plan_mermaid(_plan(), markdown_name="chat-1-plan.md")
        for step in _plan().step_list:
            assert step.summary[:40] in mermaid

    def test_mermaid_has_an_edge_per_dependency(self):
        assert plan_mermaid(_plan()).count("-->") == 1

    def test_mermaid_declares_status_classes(self):
        mermaid = plan_mermaid(_plan())
        assert "classDef" in mermaid
        assert "class " in mermaid

    def test_mermaid_truncates_long_summaries(self):
        summary = _plan().step_list[1].summary
        mermaid = plan_mermaid(_plan())
        assert summary not in mermaid
        assert summary[:40] in mermaid

    def test_mermaid_cross_references_the_markdown_file(self):
        mermaid = plan_mermaid(_plan(), markdown_name="chat-1-plan.md")
        assert "%%" in mermaid
        assert "chat-1-plan.md" in mermaid

    def test_mermaid_reports_a_missing_plan(self):
        assert "no plan" in plan_mermaid(None).lower()

    def test_markdown_renders_evidence_and_claims_for_a_step(self):
        evidence = {
            1: SimpleNamespace(
                required=True,
                reason="The step cites a source",
                domain="papers",
                attempts=1,
                evidence=[
                    SimpleNamespace(
                        query="collect inputs",
                        domain="papers",
                        file_name="paper.md",
                        headings=["Intro", "Methods"],
                        failed=False,
                    )
                ],
            )
        }
        claims = {
            1: [
                SimpleNamespace(
                    step_number=1,
                    claim="Inputs are listed",
                    cited_step=0,
                    user_attribution="",
                    source=SimpleNamespace(
                        domain="papers", file_name="paper.md", headings=["Results"]
                    ),
                    quote="The inputs are listed",
                    verdict="verified",
                    reason="",
                    origin="store",
                )
            ]
        }
        markdown = plan_markdown(
            _plan(),
            step_evidence=evidence,
            claim_verification=claims,
            exported_at="",
        )
        assert "#### Evidence" in markdown
        assert "- **Required:** yes" in markdown
        assert "- **Domain:** papers" in markdown
        assert "- **Attempts:** 1" in markdown
        assert "- **Reason:** The step cites a source" in markdown
        assert "##### Attempts" in markdown
        assert "1. **Query:** collect inputs" in markdown
        assert "   - **Domain:** papers" in markdown
        assert "   - **File:** paper.md" in markdown
        assert "   - **Headings:** Intro > Methods" in markdown
        assert "   - **Failed:** no" in markdown
        assert "#### Claims" in markdown
        assert "##### Claim 1: Inputs are listed" in markdown
        assert "- **Verdict:** verified" in markdown
        assert "- **Origin:** store" in markdown
        assert "- **File:** paper.md" in markdown
        assert "- **Headings:** Results" in markdown
        assert "**Quotes:**" in markdown
        assert "> The inputs are listed" in markdown

    def test_markdown_renders_hit_text(self):
        from klea_agent.schemas import (
            StepEvidence,
            StepEvidenceHit,
            StepEvidenceRecord,
        )

        evidence = {
            1: StepEvidenceRecord(
                required=True,
                domain="papers",
                attempts=1,
                evidence=[
                    StepEvidence(
                        query="q",
                        domain="papers",
                        file_name="paper.md",
                        headings=["Intro"],
                        hits=[
                            StepEvidenceHit(
                                file_name="paper.md",
                                headings=["Intro"],
                                text="quoted passage",
                            )
                        ],
                    )
                ],
            )
        }
        markdown = plan_markdown(_plan(), step_evidence=evidence, exported_at="")

        assert "   - **Hits:**" in markdown
        assert "     - **Hit 1:** paper.md (Intro)" in markdown
        assert "       - **Text:** quoted passage" in markdown

    def test_markdown_omits_evidence_and_claims_when_absent(self):
        baseline = plan_markdown(_plan(), exported_at="")
        empty = plan_markdown(
            _plan(), step_evidence={}, claim_verification={}, exported_at=""
        )
        absent = plan_markdown(
            _plan(), step_evidence=None, claim_verification=None, exported_at=""
        )
        assert empty == baseline
        assert absent == baseline
        assert "#### Evidence" not in baseline
        assert "#### Claims" not in baseline
        assert "not tied to a current step" not in baseline

    def test_markdown_renders_records_for_an_absent_step(self):
        evidence = {
            7: SimpleNamespace(
                required=False, reason="", domain="", attempts=0, evidence=[]
            )
        }
        markdown = plan_markdown(_plan(), step_evidence=evidence, exported_at="")
        assert "## Evidence and claims not tied to a current step" in markdown
        assert "### Step 7 (not in the current plan)" in markdown
        assert "#### Evidence" in markdown
        assert "- **Required:** no" in markdown
        assert "- **Domain:** (none)" in markdown
        assert "- **Attempts:** 0" in markdown
        assert "- **Reason:** (none)" in markdown
        assert "##### Attempts" not in markdown
        assert "#### Claims" not in markdown

    def test_markdown_truncates_a_long_quote_and_reason(self):
        long_quote = " ".join(["evidence"] * 100)
        long_reason = " ".join(["reason"] * 100)
        claims = {
            1: [
                SimpleNamespace(
                    step_number=1,
                    claim="X holds",
                    cited_step=0,
                    user_attribution="",
                    source=None,
                    quote=long_quote,
                    verdict="unverified",
                    reason=long_reason,
                    origin="store",
                )
            ]
        }
        markdown = plan_markdown(_plan(), claim_verification=claims, exported_at="")
        assert long_quote not in markdown
        assert long_quote[:100] in markdown
        assert long_reason not in markdown
        assert long_reason[:60] in markdown

    def test_markdown_renders_step_template_with_optional_fields(self):
        step = SimpleNamespace(
            step_number=1,
            summary="Collect the inputs",
            kind="tool",
            status="pending",
            depends_on=[2, 3],
            suggested_tools=["search", "read"],
            needs_input=["Which file?", "Which branch?"],
            details="Look in the repository\nand summarise the result.",
            success_criteria="Inputs are listed",
        )
        plan = SimpleNamespace(step_list=[step])
        markdown = plan_markdown(plan, exported_at="")
        assert "### Step 1: Collect the inputs" in markdown
        assert "- **Kind:** tool" in markdown
        assert "- **Status:** pending" in markdown
        assert "- **Depends on:** 2, 3" in markdown
        assert "- **Suggested tools:** search, read" in markdown
        assert "- **Needs input:**" in markdown
        assert "  - Which file?" in markdown
        assert "  - Which branch?" in markdown
        assert "<details>" in markdown
        assert "<summary>Details</summary>" in markdown
        assert "Look in the repository and summarise the result." in markdown
        assert "</details>" in markdown
        assert "#### Success criteria" in markdown
        assert "Inputs are listed" in markdown
        assert "#### Evidence" not in markdown
        assert "#### Claims" not in markdown

    def test_markdown_omits_needs_input_and_details_when_empty(self):
        step = SimpleNamespace(
            step_number=1,
            summary="Only the basics",
            kind="",
            status="",
            depends_on=[],
            suggested_tools=[],
            needs_input=[],
            details="",
            success_criteria="",
        )
        plan = SimpleNamespace(step_list=[step])
        markdown = plan_markdown(plan, exported_at="")
        assert "- **Needs input:**" not in markdown
        assert "<details>" not in markdown
        assert "- **Kind:** (none)" in markdown
        assert "- **Status:** (none)" in markdown
        assert "- **Depends on:** (none)" in markdown
        assert "- **Suggested tools:** (none)" in markdown
        assert "#### Success criteria" in markdown
        assert "(none)" in markdown

    def test_markdown_renders_unchecked_verdict_and_absent_source(self):
        claims = {
            1: [
                SimpleNamespace(
                    step_number=1,
                    claim="X holds",
                    cited_step=0,
                    user_attribution="Alice",
                    source=None,
                    quote="",
                    verdict="",
                    reason="",
                    origin="",
                )
            ]
        }
        markdown = plan_markdown(_plan(), claim_verification=claims, exported_at="")
        assert "##### Claim 1: X holds" in markdown
        assert "- **Verdict:** unchecked" in markdown
        assert "- **Origin:** (none)" in markdown
        assert "- **Domain:** (none)" in markdown
        assert "- **File:** (none)" in markdown
        assert "- **Headings:** (none)" in markdown
        assert "- **Attribution:** Alice" in markdown
        assert "**Reason:** (none)" in markdown
        assert "> (none)" in markdown
        assert "- **Cites step:**" not in markdown

    def test_markdown_renders_cited_step_and_attribution(self):
        claims = {
            1: [
                SimpleNamespace(
                    step_number=1,
                    claim="Uses the prior result",
                    cited_step=2,
                    user_attribution="Bob",
                    source=SimpleNamespace(
                        domain="notes", file_name="n.md", headings=["A", "B"]
                    ),
                    quote="quoted",
                    verdict="verified",
                    reason="checked",
                    origin="user",
                )
            ]
        }
        markdown = plan_markdown(_plan(), claim_verification=claims, exported_at="")
        assert "- **Cites step:** 2" in markdown
        assert "- **Attribution:** Bob" in markdown
        assert "- **Headings:** A > B" in markdown
        assert "**Reason:** checked" in markdown

    def test_markdown_caps_attempts_and_claims_with_overflow_lines(self):
        attempts = [
            SimpleNamespace(
                query=f"q{i}",
                domain="d",
                file_name="f.md",
                headings=[],
                failed=False,
            )
            for i in range(7)
        ]
        evidence = {
            1: SimpleNamespace(
                required=True,
                reason="",
                domain="d",
                attempts=7,
                evidence=attempts,
            )
        }
        claims = {
            1: [
                SimpleNamespace(
                    step_number=1,
                    claim=f"claim {i}",
                    cited_step=0,
                    user_attribution="",
                    source=None,
                    quote="",
                    verdict="unchecked",
                    reason="",
                    origin="store",
                )
                for i in range(12)
            ]
        }
        markdown = plan_markdown(
            _plan(),
            step_evidence=evidence,
            claim_verification=claims,
            exported_at="",
        )
        assert "5. **Query:** q4" in markdown
        assert "6. **Query:** q5" not in markdown
        assert "_2 more attempts not shown_" in markdown
        assert "##### Claim 10:" in markdown
        assert "##### Claim 11:" not in markdown
        assert "_2 more claims not shown_" in markdown

    def test_markdown_escapes_interpolated_markdown_and_html(self):
        step = SimpleNamespace(
            step_number=1,
            summary="Use *stars* and <b>html</b> & # heading",
            kind="tool",
            status="pending",
            depends_on=[],
            suggested_tools=[],
            needs_input=[],
            details="",
            success_criteria="",
        )
        plan = SimpleNamespace(step_list=[step])
        markdown = plan_markdown(plan, exported_at="")
        assert (
            "Use \\*stars\\* and &lt;b&gt;html&lt;/b&gt; &amp; \\# heading" in markdown
        )


class TestPlanCommand:
    """The ``/plan`` command writes its exports and reports the error paths."""

    @pytest.mark.asyncio
    async def test_bare_plan_reports_the_current_plan(self):
        node = _agent_node([])
        updates = await node.execute(_plan_state("/plan"))
        assert updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_markdown_verb_writes_the_file(self, tmp_path):
        target = tmp_path / "chat-1-plan.md"
        node = _agent_node([])
        updates = await node.execute(_plan_state(f"/plan markdown {target}"))
        assert target.exists()
        assert "Collect the inputs" in target.read_text()
        assert str(target) in updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_markdown_export_forwards_evidence_and_claims(self, tmp_path):
        from klea_agent.schemas import (
            ClaimVerification,
            StepEvidence,
            StepEvidenceRecord,
            StoreClaimSource,
        )

        target = tmp_path / "chat-1-plan.md"
        state = _plan_state(f"/plan markdown {target}")
        cast(Any, state).step_evidence = {
            1: StepEvidenceRecord(
                required=True,
                domain="papers",
                attempts=1,
                evidence=[StepEvidence(query="q", domain="papers", file_name="p.md")],
            )
        }
        cast(Any, state).claim_verification = {
            1: [
                ClaimVerification(
                    step_number=1,
                    claim="X holds",
                    source=StoreClaimSource(domain="papers", file_name="p.md"),
                    quote="The quote",
                    verdict="verified",
                )
            ]
        }
        node = _agent_node([])
        await node.execute(state)
        rendered = target.read_text()
        assert "#### Evidence" in rendered
        assert "- **Required:** yes" in rendered
        assert "- **Domain:** papers" in rendered
        assert "- **Attempts:** 1" in rendered
        assert "1. **Query:** q" in rendered
        assert "   - **File:** p.md" in rendered
        assert "#### Claims" in rendered
        assert "##### Claim 1: X holds" in rendered
        assert "- **Verdict:** verified" in rendered
        assert "- **Origin:** store" in rendered
        assert "**Quotes:**" in rendered
        assert "> The quote" in rendered

    @pytest.mark.asyncio
    async def test_mermaid_verb_writes_a_mmd_file(self, tmp_path):
        target = tmp_path / "chat-1-plan.mmd"
        node = _agent_node([])
        updates = await node.execute(_plan_state(f"/plan mermaid {target}"))
        assert target.exists()
        assert "-->" in target.read_text()
        assert str(target) in updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_unknown_verb_is_rejected(self):
        node = _agent_node([])
        updates = await node.execute(_plan_state("/plan nope"))
        message = updates["message_for_user"].lower()
        assert "nope" in message or "usage" in message

    @pytest.mark.asyncio
    async def test_no_plan_is_reported_instead_of_writing(self, tmp_path):
        target = tmp_path / "chat-1-plan.md"
        node = _agent_node([])
        state = _plan_state(f"/plan markdown {target}")
        cast(Any, state).plan = None
        updates = await node.execute(state)
        assert "no steps" in updates["message_for_user"].lower()
        assert not target.exists()

    @pytest.mark.asyncio
    async def test_empty_plan_is_reported_instead_of_writing(self, tmp_path):
        target = tmp_path / "chat-1-plan.md"
        node = _agent_node([])
        state = _plan_state(f"/plan markdown {target}")
        cast(Any, state).plan = SimpleNamespace(step_list=[])
        updates = await node.execute(state)
        assert "no steps" in updates["message_for_user"].lower()
        assert not target.exists()

    @pytest.mark.asyncio
    async def test_default_markdown_goes_to_the_project_root(
        self, tmp_path, monkeypatch
    ):
        # The default location is the session project root (the directory
        # ``/export`` writes to), not the client's working directory.
        monkeypatch.setattr(
            "klea_agent.commands._current_chat_name", lambda: "My-session"
        )
        root = tmp_path / "root"
        root.mkdir()
        state = _plan_state("/plan markdown")
        state.project_root = str(root)
        cast(Any, state).goal = _goal()
        node = _agent_node([])
        updates = await node.execute(state)
        exported = root / "My-session-plan.md"
        assert exported.is_file()
        assert "Collect the inputs" in exported.read_text()
        assert str(exported) in updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_default_markdown_falls_back_to_the_working_directory(
        self, tmp_path, monkeypatch
    ):
        # With no project root in the state the command falls back to the
        # process working directory (the same place the TUI ``/export`` uses).
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(
            "klea_agent.commands._current_chat_name", lambda: "My-session"
        )
        state = _plan_state("/plan markdown")
        cast(Any, state).goal = _goal()
        node = _agent_node([])
        updates = await node.execute(state)
        exported = Path.cwd() / "My-session-plan.md"
        assert exported.is_file()
        assert "Collect the inputs" in exported.read_text()
        assert str(exported) in updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_default_filename_falls_back_without_a_chat_name(
        self, tmp_path, monkeypatch
    ):
        # An empty chat name falls back to the ``/export`` stem, so the file
        # is still named (never a bare ``plan.md``).
        monkeypatch.setattr("klea_agent.commands._current_chat_name", lambda: "")
        state = _plan_state("/plan markdown")
        state.project_root = str(tmp_path)
        cast(Any, state).goal = _goal()
        node = _agent_node([])
        updates = await node.execute(state)
        exported = tmp_path / "klea-session-plan.md"
        assert exported.is_file()
        assert "Collect the inputs" in exported.read_text()
        assert str(exported) in updates["message_for_user"]

    @pytest.mark.asyncio
    async def test_default_mermaid_uses_the_chat_name(self, tmp_path, monkeypatch):
        # The Mermaid export defaults to the chat name and cross-references
        # the Markdown file of the same name.
        monkeypatch.setattr(
            "klea_agent.commands._current_chat_name", lambda: "My-session"
        )
        state = _plan_state("/plan mermaid")
        state.project_root = str(tmp_path)
        cast(Any, state).goal = _goal()
        node = _agent_node([])
        updates = await node.execute(state)
        exported = tmp_path / "My-session-plan.mmd"
        assert exported.is_file()
        content = exported.read_text()
        assert "My-session-plan.md" in content
        assert str(exported) in updates["message_for_user"]
        exported.unlink()


class TestRouter:
    def test_command_query_routes_to_node(self):
        assert command_query_router(_state("/mode scientific")) == "command"

    def test_any_leading_slash_routes_to_node(self):
        # The router only decides command-vs-general; the node validates.
        assert command_query_router(_state("/run ls")) == "command"
        assert command_query_router(_state("/help")) == "command"
        assert command_query_router(_state("/nope")) == "command"

    def test_plain_query_continues(self):
        assert command_query_router(_state("hello there")) == "continue"

    def test_escaped_literal_slash_continues(self):
        assert command_query_router(_state("//not a command")) == "continue"


@pytest.mark.asyncio
async def test_graph_wires_the_command_node(monkeypatch):
    """The compiled graph exposes the command node and its edges (ADR-0047)."""
    agent = KleaAgent(checkpoint="inmemory")
    agent.llm_models = {
        "chat": LLMModel(instance=None, model_name=""),
        "plan": LLMModel(instance=None, model_name=""),
        "tool_picker": LLMModel(instance=None, model_name=""),
        "guard": LLMModel(instance=None, model_name=""),
    }
    agent.mcp_client = None
    agent.mcp_tools = None
    agent.tools_info = {}
    agent.retriever_config = None
    monkeypatch.setattr(agent, "_export_graph_png", lambda filename: None)

    await agent._create_graph()
    assert agent.graph is not None
    graph = agent.graph.get_graph()
    names = {n.name for n in graph.nodes.values()}
    assert "Running command" in names

    edges = {(e.source, e.target) for e in graph.edges}
    assert ("Initializing", "Running command") in edges
    assert ("Running command", "__end__") in edges
    # ``/compact``'s handoff target exists and is wired (memory is on).
    assert "Compacting memory" in names
    assert ("Running command", "Compacting memory") in edges
    # ``/init`` hands off back into the normal path.
    assert ("Running command", "Determining mode") in edges

    assert await agent._command_router(_state("/mode scientific")) == "command"
    assert await agent._command_router(_state("plain query")) == "continue"
