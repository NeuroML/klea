#!/usr/bin/env python3
"""
Tests for the shared TUI components' pure helpers.

These need no app or server: the MIME renderer, the inspector/status section
builders, and the session-command routing are all pure functions.

File: tests/ui/tui/test_components.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

from klea_utils.ui.status_layout import (
    MAX_LINES,
    MIN_LINES,
    estimate_section_lines,
    section_budget_lines,
)
from klea_utils.ui.tui.components.commands import (
    CommandSuggestions,
    build_catalogue,
    handle_command,
)
from klea_utils.ui.tui.components.hitl import PermissionPanel
from klea_utils.ui.tui.components.inspector import (
    _entry_widget,
    _section_title,
    group_sections,
)
from klea_utils.ui.tui.components.scroll import KleaScroll
from klea_utils.ui.tui.components.sessions import _session_label
from klea_utils.ui.tui.components.status_panel import (
    _section_scroll,
    _section_widget,
    _usage_line,
)
from klea_utils.ui.tui.components.transcript import (
    MessageBlock,
    _render_body,
    render_message,
)
from rich.console import Group
from rich.markdown import Markdown
from rich.syntax import Syntax
from rich.text import Text


def _mode_metadata() -> dict:
    """A server-side ``/mode`` catalogue entry."""
    return {
        "name": "mode",
        "summary": "Show or set the operating mode",
        "arg_hint": "[general|scientific]",
        "side": "server",
        "klass": "session-state",
        "while_streaming": "block",
        "persists": "checkpoint",
        "capabilities": [],
        "implemented": True,
        "aliases": [],
    }


class TestSessionPresenceMarkers:
    """Session-picker row labels (presence and active markers)."""

    def test_open_elsewhere_renders_in_use_tag(self):
        label = _session_label(
            {"chat_id": "chat-1", "title": "My chat", "open_elsewhere": True},
            active=False,
        )
        assert " [in use]" in label.plain
        assert "[active]" not in label.plain

    def test_active_run_wins_over_open_elsewhere(self):
        label = _session_label(
            {
                "chat_id": "chat-1",
                "title": "My chat",
                "active": True,
                "open_elsewhere": True,
            },
            active=False,
        )
        assert " [active]" in label.plain
        assert "[in use]" not in label.plain

    def test_no_flags_renders_no_tag(self):
        label = _session_label({"chat_id": "chat-1", "title": "My chat"}, active=False)
        assert "[active]" not in label.plain
        assert "[in use]" not in label.plain

    def test_active_marker_still_leads_the_label(self):
        label = _session_label(
            {"chat_id": "chat-1", "title": "My chat", "open_elsewhere": True},
            active=True,
        )
        assert label.plain.startswith("* ")
        assert " [in use]" in label.plain


class TestRenderMessage:
    """MIME-aware transcript rendering (mirrors the web chat_bubble rules)."""

    def test_user_is_a_bold_prompt(self):
        message = {"role": "user", "text": "hi", "stamp": "x", "header": ""}
        rendered = render_message(message)
        assert isinstance(rendered, Text)
        assert rendered.plain == "hi"

    def test_agent_renders_markdown(self):
        message = {"role": "agent", "text": "# T\n\nbody", "stamp": "x", "header": ""}
        assert isinstance(render_message(message), Markdown)

    def test_diff_and_code_render_as_syntax(self):
        assert isinstance(_render_body("text/x-diff", "--- a\n+++ b", "d"), Syntax)
        assert isinstance(_render_body("text/x-patch", "p", "p"), Syntax)
        assert isinstance(_render_body("text/x-python", "print(1)", ""), Syntax)

    def test_media_falls_back_to_text(self):
        assert isinstance(_render_body("image/png", "AAAA", "fallback"), Markdown)
        assert isinstance(_render_body("audio/mpeg", "AAAA", "fallback"), Markdown)

    def test_plain_and_markdown_render_as_markdown(self):
        assert isinstance(_render_body("", "plain", "plain"), Markdown)
        assert isinstance(_render_body("text/markdown", "**x**", ""), Markdown)

    def test_tool_block_has_a_header(self):
        message = {
            "role": "tool",
            "text": "d",
            "stamp": "x",
            "header": "edit foo.py",
            "mime": "text/x-diff",
            "data": "--- a\n+++ b",
        }
        rendered = render_message(message)
        assert type(rendered).__name__ == "Group"
        group = cast(Group, rendered)
        assert isinstance(group.renderables[0], Text)
        assert isinstance(group.renderables[-1], Syntax)

    def test_error_header_uses_the_given_style(self):
        """An errored tool header uses the caller-supplied (theme) style."""
        message = {
            "role": "tool",
            "text": "d",
            "stamp": "x",
            "header": "edit foo.py",
            "is_error": True,
        }
        rendered = render_message(message, error_style="bold #ff0000")
        group = cast(Group, rendered)
        header = group.renderables[0]
        assert isinstance(header, Text)
        assert "#ff0000" in str(header.style)


class TestMessageBlock:
    """The transcript message wrapper's role styling."""

    def test_role_class_is_set(self):
        assert MessageBlock({"role": "user", "text": "hi"}).has_class("message-user")
        assert MessageBlock({"role": "agent", "text": "hi"}).has_class("message-agent")
        assert MessageBlock({"role": "tool", "text": "hi"}).has_class("message-tool")


class TestGroupSections:
    """Inspector per-query grouping."""

    def test_groups_by_marker(self):
        entries = [
            {"type": "query", "text": "q1", "stamp": "10:00"},
            {"type": "inspect", "heading": "a", "details": {}},
            {"type": "inspect", "heading": "b", "details": {}},
            {"type": "query", "text": "q2", "stamp": "10:05"},
            {"type": "inspect", "heading": "c", "details": {}},
        ]
        sections = group_sections(entries)
        assert len(sections) == 2
        assert sections[0][0]["text"] == "q1" and len(sections[0][1]) == 2
        assert sections[1][0]["text"] == "q2" and len(sections[1][1]) == 1

    def test_markerless_entries_get_a_synthetic_section(self):
        sections = group_sections([{"type": "inspect", "heading": "x"}])
        assert len(sections) == 1
        assert sections[0][1][0]["heading"] == "x"

    def test_section_title_has_stamp_and_query(self):
        title = _section_title({"text": "hello", "stamp": "10:00"})
        assert "10:00" in title and "hello" in title

    def test_entry_widget_title_has_heading_and_timing(self):
        widget = _entry_widget(
            {"heading": "Planner", "timing_seconds": 1.5, "details": {"x": 1}}
        )
        assert "Planner" in str(widget.title) and "1.5" in str(widget.title)


class TestStatusPanelHelpers:
    """Status-panel section builders."""

    def test_small_plan_body_takes_the_floor_budget(self):
        """A one-item plan body is capped at the floor, not left unbounded."""
        section = {
            "display": "Goal: short plan",
            "content": [{"type": "items", "items": [{"text": "Step 1/1: read"}]}],
        }
        assert estimate_section_lines(section) == 1
        assert section_budget_lines(section) == MIN_LINES
        scroll = _section_scroll(section, collapsed=False)
        assert isinstance(scroll, KleaScroll)
        assert scroll.styles.max_height is not None

    def test_long_body_is_capped_at_the_maximum_budget(self):
        """A long fan-out body never exceeds the ceiling budget."""
        section = {
            "content": [
                {
                    "type": "items",
                    "items": [{"text": f"Step {index}/60: run"} for index in range(60)],
                }
            ]
        }
        assert estimate_section_lines(section) > MAX_LINES
        assert section_budget_lines(section) == MAX_LINES
        scroll = _section_scroll(section, collapsed=False)
        assert scroll.styles.max_height is not None

    def test_section_body_is_wrapped_in_a_klea_scroll(self):
        """A section body is wrapped in a budgeted KleaScroll."""
        section = {"display": "Goal: wrapped"}
        scroll = _section_scroll(section, collapsed=False)
        assert isinstance(scroll, KleaScroll)
        assert "status-section-body" in scroll.classes
        assert scroll.styles.max_height is not None

    async def test_mounted_section_body_children_live_in_its_klea_scroll(self):
        """Once mounted, the body widgets sit inside the KleaScroll."""
        from textual.app import App

        section = {"display": "Goal: wrapped"}

        class _Harness(App):
            def compose(self):
                yield _section_widget("plan", section)

        app = _Harness()
        async with app.run_test() as pilot:
            await pilot.pause()
            scroll = app.query_one(KleaScroll)
            assert list(scroll.children)

    def test_collapsed_section_body_cannot_take_focus(self):
        """A collapsed body never takes focus away from the pane's scroll."""
        section = {
            "content": [
                {
                    "type": "items",
                    "items": [{"text": f"Step {index}/20: run"} for index in range(20)],
                }
            ]
        }
        assert _section_scroll(section, collapsed=True).can_focus is False
        assert _section_scroll(section, collapsed=False).can_focus is True

    def test_usage_line(self):
        assert _usage_line({"input_tokens": 10, "output_tokens": 5}) == ("10 in/5 out")
        # Large totals are abbreviated in the compact heading.
        assert _usage_line({"input_tokens": 123456, "output_tokens": 7890}) == (
            "123.5k in/7.9k out"
        )
        # Cached reads are a subset of input and shown only when present.
        assert (
            _usage_line({"input_tokens": 10, "output_tokens": 5, "cached_tokens": 4})
            == "10 in/5 out/4 cached"
        )

    def test_section_widget_uses_heading(self):
        widget = _section_widget("Planner", {"heading": "Plan", "display": "a\nb"})
        assert widget.title == "Plan"


class TestHandleCommand:
    """Session-command routing (ADR-0047)."""

    def test_non_command_and_escape_forward(self):
        catalogue = build_catalogue([_mode_metadata()])
        assert handle_command("hello", catalogue) is None
        assert handle_command("//foo", catalogue) is None

    def test_server_command_forwards(self):
        catalogue = build_catalogue([_mode_metadata()])
        assert handle_command("/mode general", catalogue) is None

    def test_client_help_renders_locally(self):
        catalogue = build_catalogue([_mode_metadata()])
        result = handle_command("/help", catalogue)
        assert result is not None
        assert any("Available commands" in line for line in result.output)

    def test_unknown_command_is_an_error(self):
        catalogue = build_catalogue([_mode_metadata()])
        result = handle_command("/bogus", catalogue)
        assert result is not None and "Unknown command" in result.error

    def test_catalogue_not_loaded(self):
        result = handle_command("/help", None)
        assert result is not None and "not loaded" in result.error

    def test_exit_calls_the_service_hook(self):
        calls: list[str] = []
        result = handle_command(
            "/exit",
            build_catalogue([]),
            services={"exit_app": lambda: calls.append("exit")},
        )
        assert calls == ["exit"]
        assert result is not None and result.error == ""

    def test_exit_without_the_hook_fails(self):
        result = handle_command("/exit", build_catalogue([]))
        assert result is not None and "not supported" in result.error

    def test_new_calls_the_service_hook(self):
        calls: list[str] = []
        result = handle_command(
            "/new",
            build_catalogue([]),
            services={"new_chat": lambda: calls.append("new")},
        )
        assert calls == ["new"]
        assert result is not None and result.error == ""

    def test_new_without_the_hook_fails(self):
        result = handle_command("/new", build_catalogue([]))
        assert result is not None and "not supported" in result.error


class TestCommandSuggestions:
    """The ``/``-autocomplete matcher."""

    def test_prefix_matches_available_commands(self):
        catalogue = build_catalogue([_mode_metadata()])
        assert [c.name for c in CommandSuggestions.matches("/m", catalogue)] == [
            "mode",
            "model",
        ]

    def test_alias_prefix_matches_the_command(self):
        metadata = _mode_metadata()
        metadata["aliases"] = ["md"]
        catalogue = build_catalogue([metadata])
        # ``mode`` does not start with ``md``, so the match is the alias.
        assert [c.name for c in CommandSuggestions.matches("/md", catalogue)] == [
            "mode"
        ]
        # A space still ends the completion, alias or not.
        assert CommandSuggestions.matches("/md ", catalogue) == []

    def test_space_ends_completion(self):
        catalogue = build_catalogue([_mode_metadata()])
        assert CommandSuggestions.matches("/mode ", catalogue) == []

    def test_non_command_value_has_no_matches(self):
        catalogue = build_catalogue([_mode_metadata()])
        assert CommandSuggestions.matches("hi", catalogue) == []

    def test_no_catalogue_has_no_matches(self):
        assert CommandSuggestions.matches("/", None) == []


class TestPermissionPanelHelpers:
    """The permission panel's per-request options and context hint."""

    def test_step_lines_render_bounded_lines(self):
        """Plan-step context renders one bounded ``Step N:`` line per step."""
        lines = PermissionPanel._step_lines(
            {
                "steps": [
                    {"step_number": 1, "summary": "  Read   the config "},
                    {"step_number": 2, "summary": "x" * 400},
                ]
            }
        )

        assert lines[0] == "Step 1: Read the config"
        assert lines[1].startswith("Step 2: ")
        assert lines[1].endswith("...")
        assert len(lines[1]) == len("Step 2: ") + 160 + len("...")

    def test_step_lines_absent_is_empty(self):
        """An ask without step context renders no step lines."""
        assert PermissionPanel._step_lines({}) == []
        assert PermissionPanel._step_lines({"steps": []}) == []

    def test_per_path_headings_lowest_step_with_coverage_on_first(self):
        """Each request gets its lowest step heading; coverage lands on the first."""
        requests = [
            {
                "path": "/a",
                "steps": [
                    {"step_number": 2, "summary": "Second"},
                    {"step_number": 1, "summary": "First"},
                ],
            },
            {"path": "/b", "steps": [{"step_number": 1, "summary": "First"}]},
            {"path": "/c", "steps": [{"step_number": 3, "summary": "Third"}]},
        ]

        headings = PermissionPanel._per_path_headings(requests)

        assert headings[1][0] == "Step 1: First"
        assert headings[2][0] == "Step 1: First"
        # The group's coverage counts appear once, on its first path only.
        assert headings[1][1] == "2 paths: 2 unknown"
        assert headings[2][1] == ""
        assert headings[3] == ("Step 3: Third", "1 path: 1 unknown")

    def test_per_path_headings_empty_without_step_context(self):
        """A request carrying no step context gets no per-path heading."""
        assert PermissionPanel._per_path_headings([{"path": "/a"}]) == {}

    async def test_compose_puts_each_heading_inside_its_own_request_pane(self):
        """A multi-request ask moves the step heading into each path's pane."""
        from klea_utils.ui.tui.components.selectable import SelectableStatic
        from textual.app import App

        ask = {
            "kind": "permission",
            "requests": [
                {"path": "/a", "steps": [{"step_number": 1, "summary": "First"}]},
                {"path": "/b", "steps": [{"step_number": 2, "summary": "Second"}]},
            ],
            "interrupt_id": "i1",
        }

        class _Harness(App):
            def compose(self):
                yield PermissionPanel(ask)

        app = _Harness()
        async with app.run_test() as pilot:
            await pilot.pause()
            panel = app.query_one(PermissionPanel)
            panes = list(panel.query(".perm-request"))
            assert len(panes) == 2
            first = [
                str(widget.render()) for widget in panes[0].query(SelectableStatic)
            ]
            second = [
                str(widget.render()) for widget in panes[1].query(SelectableStatic)
            ]
            assert any("Step 1: First" in text for text in first)
            assert any("1. Outside project path: /a" in text for text in first)
            assert any("Step 2: Second" in text for text in second)
            assert any("2. Outside project path: /b" in text for text in second)
            # Each heading is rendered exactly once, inside its own path pane,
            # never a second time as a group heading above the panes.
            all_texts = [
                str(widget.render()) for widget in panel.query(SelectableStatic)
            ]
            assert sum("Step 1: First" in text for text in all_texts) == 1
            assert sum("Step 2: Second" in text for text in all_texts) == 1

    async def test_compose_single_request_keeps_flat_grouped_layout(self):
        """One request keeps the flat layout: heading above, path in the pane."""
        from klea_utils.ui.tui.components.selectable import SelectableStatic
        from textual.app import App

        ask = {
            "kind": "permission",
            "requests": [
                {"path": "/a", "steps": [{"step_number": 1, "summary": "First"}]},
            ],
            "interrupt_id": "i1",
        }

        class _Harness(App):
            def compose(self):
                yield PermissionPanel(ask)

        app = _Harness()
        async with app.run_test() as pilot:
            await pilot.pause()
            panel = app.query_one(PermissionPanel)
            panes = list(panel.query(".perm-request"))
            assert len(panes) == 1
            pane_texts = [
                str(widget.render()) for widget in panes[0].query(SelectableStatic)
            ]
            assert any("1. Outside project path: /a" in text for text in pane_texts)
            # The single path keeps the group heading above its pane.
            assert not any("Step 1: First" in text for text in pane_texts)
            payload_texts = [
                str(widget.render()) for widget in panel.query(SelectableStatic)
            ]
            assert sum("Step 1: First" in text for text in payload_texts) == 1

    def test_step_static_is_a_bold_heading_set_apart(self):
        """The step heading is bold and carries a blank line above it."""
        heading = PermissionPanel._step_static("Step 1: Read the config")
        renderable = heading.content
        assert isinstance(renderable, Text)

        # The blank line rides on the heading's own renderable, so it cannot
        # collapse into, or double up with, the panel's separators.
        assert renderable.plain == "\nStep 1: Read the config"

        # The heading text itself is bold; the span starts after that newline.
        bold = [
            span
            for span in renderable.spans
            if isinstance(span.style, str) and span.style == "bold"
        ]
        assert len(bold) == 1
        assert bold[0].start == 1
        assert bold[0].end == len("\nStep 1: Read the config")

        # The optional coverage line rides below the heading on the same
        # renderable, dim so it reads as a note, and is never bold.
        covered = PermissionPanel._step_static(
            "Step 1: Read the config", "2 paths: 2 outside the project"
        )
        covered_text = covered.content
        assert isinstance(covered_text, Text)
        assert covered_text.plain == (
            "\nStep 1: Read the config\n2 paths: 2 outside the project"
        )
        dim = [
            span
            for span in covered_text.spans
            if isinstance(span.style, str) and span.style == "dim"
        ]
        assert len(dim) == 1
        assert (
            covered_text.plain[dim[0].start : dim[0].end]
            == "2 paths: 2 outside the project"
        )

    def test_step_static_caps_a_long_summary_with_an_ellipsis(self):
        """An over-long step summary wraps to two lines and ends in ``...``."""
        line = "Step 1: " + " ".join(["word"] * 60)
        heading = PermissionPanel._step_static(line)
        renderable = heading.content
        assert isinstance(renderable, Text)

        body = renderable.plain.split("\n", 1)[1]
        lines = body.splitlines()
        assert lines[0].startswith("Step 1: word")
        assert len(lines) == PermissionPanel.STEP_HEADING_MAX_LINES
        assert lines[-1].endswith("...")
        for rendered in lines:
            assert len(rendered) <= PermissionPanel.STEP_HEADING_WRAP_CHARS

    def test_group_coverage_counts_the_requests_by_kind(self):
        """The coverage line counts each request tier under the heading."""
        group = cast(
            list[tuple[int, Mapping[str, Any], str]],
            [
                (1, {"kind": "outside", "path": "/a"}, ""),
                (2, {"kind": "outside", "path": "/b"}, ""),
                (3, {"kind": "sensitive", "path": "/c"}, ""),
            ],
        )
        assert PermissionPanel._group_coverage(group) == (
            "3 paths: 2 outside the project, 1 sensitive"
        )
        assert (
            PermissionPanel._group_coverage(
                [(1, {"kind": "sensitive", "path": "/c"}, "")]
            )
            == "1 path: 1 sensitive"
        )
        assert (
            PermissionPanel._group_coverage([(1, {"path": "/a"}, "")])
            == "1 path: 1 unknown"
        )
        assert PermissionPanel._group_coverage([]) == ""

    def test_group_also_unions_the_further_steps_once(self):
        """The multi-step hint is unioned once per group, never per row."""
        import inspect

        group = cast(
            list[tuple[int, Mapping[str, Any], str]],
            [
                (
                    1,
                    {"path": "/a", "steps": [{"step_number": 1, "summary": "A"}]},
                    "",
                ),
                (
                    2,
                    {
                        "path": "/b",
                        "steps": [
                            {"step_number": 1},
                            {"step_number": 3, "summary": "C"},
                        ],
                    },
                    "",
                ),
            ],
        )
        assert PermissionPanel._group_also(group) == "Also serves step 3"
        assert PermissionPanel._group_also([(1, {"path": "/a"}, "")]) == ""

        # The hint is emitted only beneath the heading: ``compose`` no longer
        # carries the per-row hint, so a path row can never repeat it.
        source = inspect.getsource(PermissionPanel.compose)
        assert "if also:" not in source

    def test_groups_place_requests_under_their_step(self):
        """Requests group under their step heading, in ascending step order."""
        groups = PermissionPanel._groups(
            [
                {"path": "/b", "steps": [{"step_number": 2, "summary": "Second"}]},
                {"path": "/a", "steps": [{"step_number": 1, "summary": "First"}]},
                {"path": "/c"},
            ]
        )

        assert [heading for heading, _ in groups] == [
            "Step 1: First",
            "Step 2: Second",
            PermissionPanel.OTHER_HEADING,
        ]
        assert [item[1]["path"] for item in groups[0][1]] == ["/a"]
        assert [item[1]["path"] for item in groups[1][1]] == ["/b"]
        # The step-less request lands in the single trailing bucket.
        assert [item[1]["path"] for item in groups[2][1]] == ["/c"]
        # The global 1-based display number is preserved, not renumbered.
        assert [item[0] for item in groups[0][1]] == [2]
        assert [item[0] for item in groups[2][1]] == [3]

    def test_groups_put_multi_step_request_under_lowest_step(self):
        """A request serving several steps sits under its lowest step number."""
        groups = PermissionPanel._groups(
            [
                {
                    "path": "/a",
                    "steps": [
                        {"step_number": 2, "summary": "Second"},
                        {"step_number": 1, "summary": "First"},
                    ],
                }
            ]
        )

        assert len(groups) == 1
        heading, items = groups[0]
        assert heading == "Step 1: First"
        assert items[0][0] == 1
        assert items[0][1]["path"] == "/a"
        assert items[0][2] == "Also serves step 2"

    def test_groups_flat_without_step_context(self):
        """With no per-request step context the grouping is flat."""
        requests = [{"path": "/a"}, {"path": "/b"}]
        groups = PermissionPanel._groups(requests)

        assert groups == [("", [(1, requests[0], ""), (2, requests[1], "")])]

    def test_guess_options_include_not_a_path(self):
        assert PermissionPanel._options({"confidence": "guess"}) == (
            "once",
            "session",
            "not_a_path",
            "deny",
        )

    def test_non_guess_options_exclude_not_a_path(self):
        assert PermissionPanel._options({"confidence": "declared"}) == (
            "once",
            "session",
            "deny",
        )

    def test_hint_shows_tool_argument_and_value(self):
        hint = PermissionPanel._hint(
            {
                "kind": "outside",
                "tool": "read_file",
                "argument": "path",
                "raw": "/etc/hosts",
                "confidence": "guess",
            }
        )
        assert "read_file" in hint
        assert "path" in hint
        assert "/etc/hosts" in hint

    def test_hint_shows_detected_token_for_command_guesses(self):
        hint = PermissionPanel._hint(
            {
                "kind": "outside",
                "tool": "run_command",
                "argument": "command",
                "raw": "/dev/null",
                "argument_preview": "tee x > /dev/null",
                "confidence": "guess",
                "source": "value:command",
            }
        )
        assert "Detected token: /dev/null" in hint

    @staticmethod
    def _bold_text(rendered: Text) -> set[str]:
        """Return the plain substrings *rendered* carries in a bold span."""
        return {
            rendered.plain[span.start : span.end]
            for span in rendered.spans
            if "bold" in str(span.style)
        }

    def test_hint_renderable_bolds_key_labels_for_both_tiers(self):
        """Detected and declared requests bold every field heading."""
        request = {
            "tool": "run_command",
            "argument": "command",
            "raw": "/dev/null",
            "argument_preview": "tee x > /dev/null",
            "preview_token_start": 8,
            "preview_token_end": 17,
            "preview_omitted_before": 0,
            "preview_omitted_after": 0,
        }
        tiers = (
            {"confidence": "guess", "source": "value:command"},
            {
                "confidence": "declared",
                "confidence_reason": "declared by the tool",
                "source": "checkpaths:path",
            },
        )
        for tier in tiers:
            rendered = PermissionPanel._hint_renderable({**request, **tier})
            assert isinstance(rendered, Text)
            bold = self._bold_text(rendered)
            for label in ("Tool: ", "Argument: ", "Detected path: ", "Context: "):
                assert label in bold

    def test_hint_fallback_bolds_key_labels_for_both_tiers(self):
        """The no-offsets fallback is styled text with bold key labels."""
        request = {
            "tool": "run_command",
            "argument": "command",
            "raw": "/etc/hosts",
            "preview_token_start": -1,
            "preview_token_end": -1,
        }
        tiers = (
            {"confidence": "guess", "source": "value:command"},
            {"confidence": "declared", "source": "checkpaths:path"},
        )
        for tier in tiers:
            full = {**request, **tier}
            rendered = PermissionPanel._hint_renderable(full)
            assert isinstance(rendered, Text)
            bold = self._bold_text(rendered)
            assert "run_command" in bold
            assert "command" in bold
            assert "Source: " in bold
            assert rendered == PermissionPanel._hint(full)

    def test_hint_fallback_bolds_the_detected_token_label(self):
        """The fallback's detected-token heading is bold as well."""
        request = {
            "tool": "run_command",
            "argument": "command",
            "raw": "/etc/hosts",
            "preview_token_start": -1,
            "preview_token_end": -1,
            "confidence": "guess",
            "source": "value:command",
        }
        rendered = PermissionPanel._hint_renderable(request)
        assert "Detected token: /etc/hosts" in rendered
        assert "Detected token: " in self._bold_text(rendered)

    def test_coverage_bolds_the_key_label(self):
        coverage = PermissionPanel._coverage(
            {"covered_paths_display": ["/tmp/a", "/tmp/b"]}
        )
        assert isinstance(coverage, Text)
        assert "Covers:" in self._bold_text(coverage)
        assert coverage == "Covers:\n- /tmp/a\n- /tmp/b"

    def test_scope_bolds_the_key_label(self):
        from klea_utils.ui.tui.components.hitl import _permission_scope

        scope = _permission_scope(
            {"kind": "outside", "path": "/tmp/x/file.txt", "directory": "/tmp/x"}
        )
        assert isinstance(scope, Text)
        assert "Session approval covers: " in self._bold_text(scope)
        assert scope == "Session approval covers: /tmp/x"

    def test_coverage_lists_multiple_paths(self):
        coverage = PermissionPanel._coverage(
            {"covered_paths_display": ["/tmp/a", "/tmp/b"]}
        )
        assert "Covers:" in coverage
        assert "/tmp/a" in coverage
        assert "/tmp/b" in coverage

    def test_coverage_is_empty_for_one_path(self):
        assert PermissionPanel._coverage({"covered_paths_display": ["/tmp/a"]}) == ""

    def test_hint_renderable_highlights_the_detected_token(self):
        """The styled hint reverse-styles exactly the detected token span."""
        request = {
            "kind": "outside",
            "tool": "run_command",
            "argument": "command",
            "raw": "/dev/null",
            "argument_preview": "tee x > /dev/null",
            "preview_token_start": 8,
            "preview_token_end": 17,
            "preview_omitted_before": 0,
            "preview_omitted_after": 0,
            "argument_length": 18,
            "token_line": 1,
            "confidence": "guess",
            "source": "value:command",
        }
        rendered = PermissionPanel._hint_renderable(request)

        assert isinstance(rendered, Text)
        assert "Detected path" in rendered.plain
        # The "Detected path: " heading itself is bold-styled.
        heading_start = rendered.plain.index("Detected path: ")
        heading_end = heading_start + len("Detected path: ")
        bold_spans = [span for span in rendered.spans if str(span.style) == "bold"]
        assert any(
            span.start <= heading_start and span.end >= heading_end
            for span in bold_spans
        )
        reverse_spans = [
            span for span in rendered.spans if str(span.style) == "reverse"
        ]
        assert len(reverse_spans) == 1
        span = reverse_spans[0]
        assert span.end - span.start == 17 - 8
        assert rendered.plain[span.start : span.end] == "/dev/null"

    def test_hint_renderable_falls_back_without_offsets(self):
        """A request without token offsets degrades to the plain hint string."""
        request = {
            "kind": "outside",
            "tool": "read_file",
            "argument": "path",
            "raw": "/etc/hosts",
            "confidence": "guess",
            "source": "value:path",
            "preview_token_start": -1,
            "preview_token_end": -1,
        }
        rendered = PermissionPanel._hint_renderable(request)

        assert isinstance(rendered, Text)
        assert rendered == PermissionPanel._hint(request)


class TestSessionLabel:
    """Session-picker rows show only the title and chat id."""

    def test_label_has_title_and_chat_id(self):
        label = _session_label({"chat_id": "c1", "title": "Chat"}, active=False)
        assert label.plain.splitlines()[0].strip() == "Chat  c1"

    def test_label_marks_active_session(self):
        active = _session_label(
            {"chat_id": "c1", "title": "Chat", "active": True}, active=False
        )
        inactive = _session_label(
            {"chat_id": "c1", "title": "Chat", "active": False}, active=False
        )
        absent = _session_label({"chat_id": "c1", "title": "Chat"}, active=False)
        assert "[active]" in active.plain
        assert "[active]" not in inactive.plain
        assert "[active]" not in absent.plain

    def test_delete_chat_refusal_keeps_local_store(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        from klea_utils.ui import client as ui_client
        from klea_utils.ui import state as ui_state
        from klea_utils.ui.tui import app as tui_app

        async def _refuse(*args, **kwargs):
            return ui_client.DeleteChatResult(False, "active_run")

        monkeypatch.setattr(ui_client, "delete_chat_on_server", _refuse)
        original_chats = dict(ui_state.chats)
        ui_state.chats.clear()
        ui_state.ensure_chat("u1", "c1")["name"] = "Chat"
        notifications = []
        fake = SimpleNamespace(
            _client_id="cid-test",
            ctx=SimpleNamespace(server_url="http://test", user_id="u1", chat_id="c1"),
            notify=lambda message, severity=None: notifications.append(
                (message, severity)
            ),
        )
        app_cls = next(
            obj
            for obj in vars(tui_app).values()
            if isinstance(obj, type) and hasattr(obj, "_delete_chat")
        )
        method = getattr(app_cls._delete_chat, "__wrapped__", app_cls._delete_chat)
        try:
            asyncio.run(method(fake, "c1"))
            assert "u1:c1" in ui_state.chats
            assert notifications == [
                (
                    "This chat has an active run. Stop it before deleting.",
                    "warning",
                )
            ]
        finally:
            ui_state.chats.clear()
            ui_state.chats.update(original_chats)

    def test_delete_chat_success_removes_local_store(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace

        from klea_utils.ui import client as ui_client
        from klea_utils.ui import state as ui_state
        from klea_utils.ui.tui import app as tui_app

        async def _delete(*args, **kwargs):
            return True

        monkeypatch.setattr(ui_client, "delete_chat_on_server", _delete)
        original_chats = dict(ui_state.chats)
        ui_state.chats.clear()
        ui_state.ensure_chat("u1", "c1")["name"] = "Chat"

        class _FakeApp:
            def __init__(self):
                # A different active chat so only the pop + refresh runs.
                self.ctx = SimpleNamespace(
                    server_url="http://test", user_id="u1", chat_id="other"
                )
                self.notifications = []

            def notify(self, message, severity=None):
                self.notifications.append((message, severity))

            def __getattr__(self, name):
                async def _noop(*args, **kwargs):
                    return None

                return _noop

        fake = _FakeApp()
        app_cls = next(
            obj
            for obj in vars(tui_app).values()
            if isinstance(obj, type) and hasattr(obj, "_delete_chat")
        )
        method = getattr(app_cls._delete_chat, "__wrapped__", app_cls._delete_chat)
        try:
            asyncio.run(method(fake, "c1"))
            assert "u1:c1" not in ui_state.chats
            assert fake.notifications == []
        finally:
            ui_state.chats.clear()
            ui_state.chats.update(original_chats)

    def test_label_does_not_include_the_preview(self):
        label = _session_label(
            {"chat_id": "c1", "title": "Chat", "preview": "what is X?"},
            active=False,
        )
        assert "\n" not in label.plain
        assert "what is X?" not in label.plain


def test_inspector_entry_drops_blacklisted_details(monkeypatch) -> None:
    """The TUI inspector entry body drops not-displayed details keys.

    ``NodeStreamData.details`` rides inside the entry's ``details`` mapping as
    an empty mapping; the renderer must filter it out so no stray ``{}`` prints.
    """
    from klea_utils.ui.tui.components import inspector as inspector_mod

    captured: dict[str, object] = {}

    def fake_format(details):
        captured["details"] = details
        return "formatted"

    monkeypatch.setattr(inspector_mod, "format_details", fake_format)
    inspector_mod._entry_widget(
        {
            "type": "inspect",
            "heading": "a",
            "details": {"details": {}, "route": "task"},
        }
    )
    assert captured["details"] == {"route": "task"}


class TestStatusPanelStylesheet:
    """The status panel's CSS is valid and its heading renders on two lines."""

    async def test_refreshed_heading_keeps_the_goal_on_its_own_line(self) -> None:
        """The live plan heading keeps the goal on its own line after a refresh.

        The heading comes from the real emitter
        (:meth:`klea_agent.schemas.PlanSchema.status_heading`), the panel is the
        real :class:`StatusPanel` mounted under the real app stylesheet
        (``KleaTuiApp.CSS``), and the same ``plan`` section is fed twice: the
        Planner mounts it and the Evaluator updates it in place on every tool
        round.  The panel renders the emitter's own two-line heading here; no
        stored-heading rewriting happens on this path.
        """
        from klea_agent.schemas import PlanSchema, StepSchema
        from klea_utils.ui.tui.app import KleaTuiApp
        from klea_utils.ui.tui.components.status_panel import StatusPanel
        from textual.app import App

        steps = [
            StepSchema.model_construct(
                step_number=1, kind="tool", status="done", summary="first"
            ),
            StepSchema.model_construct(
                step_number=2, kind="tool", status="running", summary="second"
            ),
        ]
        plan = PlanSchema.model_construct(step_list=steps, status="running")
        goal = (
            "Validate that the live plan status heading renders the entire "
            "goal on its own line inside the status pane at 120 and 80 "
            "columns, even when the goal is long enough that the heading "
            "must wrap across several rows of the terminal window."
        )
        heading = plan.status_heading(goal=goal)
        assert "\nGoal: " in heading, "emitter must keep the goal on its own line"

        def assert_goal_keeps_its_own_line(rows: list[str], where: str) -> None:
            """Fail when the metrics and the goal share a rendered line."""
            clean = [row.replace("\xa0", " ") for row in rows]
            metrics = [i for i, row in enumerate(clean) if "Plan (" in row]
            goal_rows = [i for i, row in enumerate(clean) if "Goal:" in row]
            assert metrics, f"{where}: no metrics line rendered: {clean!r}"
            assert goal_rows, f"{where}: no Goal: line rendered: {clean!r}"
            assert min(goal_rows) > min(metrics), (
                f"{where}: Goal: must start on a later line than the metrics: {clean!r}"
            )
            assert not any(
                "Plan (" in clean[i] and "Goal:" in clean[i] for i in goal_rows
            ), f"{where}: the goal wrapped back onto the metrics line: {clean!r}"
            rendered = "".join("".join(clean).split())
            assert "".join(f"Goal: {goal}".split()) in rendered, (
                f"{where}: the full goal must render untruncated: {clean!r}"
            )

        def plan_state(summary: str) -> dict[str, Any]:
            """Build the chat state carrying the live ``plan`` section."""
            return {
                "state_sections": {
                    "plan": {
                        "heading": heading,
                        "display": "step one\nstep two",
                        "summary": summary,
                        "details": {},
                        "preformatted": True,
                    }
                },
                "model_info": {},
                "token_usage": {},
            }

        def rendered_heading_rows(app: App, panel: StatusPanel) -> list[str]:
            """Return the plan section's rendered title rows."""
            titles = [
                widget
                for widget in app.query("*")
                if type(widget).__name__ == "CollapsibleTitle"
            ]
            assert titles, "the plan section's CollapsibleTitle should be mounted"
            title = titles[0]
            return [title.render_line(row).text for row in range(title.size.height)]

        class _Harness(App):
            CSS = KleaTuiApp.CSS

            def compose(self):
                yield StatusPanel(ctx=None, id="status")

        app = _Harness()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            panel = app.query_one(StatusPanel)

            await panel.set_state(plan_state("2 step(s); status=running"))
            panel.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()

            rows = rendered_heading_rows(app, panel)
            assert len(rows) >= 2, f"expected a two-line heading, got {rows!r}"
            assert_goal_keeps_its_own_line(rows, "first mount")

            # The Planner -> Evaluator path refreshes the same section in place.
            await panel.set_state(plan_state("2 step(s); status=done"))
            panel.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()

            rows = rendered_heading_rows(app, panel)
            assert len(rows) >= 2, f"expected a two-line heading, got {rows!r}"
            assert_goal_keeps_its_own_line(rows, "refresh")

    async def test_plan_heading_and_body_are_separated_by_a_blank_row(self) -> None:
        """The plan heading keeps exactly one blank row above its body.

        The title and the body sit inside the same ``Collapsible``, so the top
        padding on ``Contents`` is the only thing separating them: losing it
        stacks the body directly under the heading.
        """
        from klea_utils.ui.tui.app import KleaTuiApp
        from klea_utils.ui.tui.components.status_panel import StatusPanel
        from textual.app import App

        state = {
            "state_sections": {
                "plan": {
                    "heading": "Plan (1/2, 50%)\nGoal: " + "x" * 40,
                    "display": "step one\nstep two",
                    "summary": "2 step(s); status=running",
                    "details": {},
                    "preformatted": True,
                }
            },
            "model_info": {},
            "token_usage": {},
        }

        class _Harness(App):
            CSS = KleaTuiApp.CSS

            def compose(self):
                yield StatusPanel(ctx=None, id="status")

        app = _Harness()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            panel = app.query_one(StatusPanel)
            await panel.set_state(state)
            panel.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()
            titles = [
                widget
                for widget in app.query("*")
                if type(widget).__name__ == "CollapsibleTitle"
            ]
            assert titles, "the plan section's CollapsibleTitle should be mounted"
            title_region = titles[0].region
            body_region = panel.query_one(KleaScroll).region
            gap = body_region.y - (title_region.y + title_region.height)

        assert gap == 1, (
            f"expected exactly one blank row between the plan heading "
            f"({title_region!r}) and its body ({body_region!r}), got {gap}"
        )

    async def test_tool_execution_heading_and_body_are_separated_by_a_blank_row(
        self,
    ) -> None:
        """The "Tool Execution" section keeps exactly one blank row above its body.

        "Tool Execution" arrives as a streamed ``NodeStreamData.heading`` and is
        rendered through the same status-section path as the plan, so it must
        honour the same ``Collapsible > Contents { padding-top: 1 }`` spacing:
        losing it stacks the body directly under the heading.
        """
        from klea_utils.ui.tui.app import KleaTuiApp
        from klea_utils.ui.tui.components.status_panel import StatusPanel
        from textual.app import App

        state = {
            "state_sections": {
                "tool_execution": {
                    "heading": "Tool Execution",
                    "display": "calling find_files\ncalling tool two",
                    "summary": "2 tool call(s); status=running",
                    "details": {},
                    "preformatted": True,
                }
            },
            "model_info": {},
            "token_usage": {},
        }

        class _Harness(App):
            CSS = KleaTuiApp.CSS

            def compose(self):
                yield StatusPanel(ctx=None, id="status")

        app = _Harness()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            panel = app.query_one(StatusPanel)
            await panel.set_state(state)
            panel.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()
            titles = [
                widget
                for widget in app.query("*")
                if type(widget).__name__ == "CollapsibleTitle"
            ]
            assert titles, (
                "the Tool Execution section's CollapsibleTitle should be mounted"
            )
            title_region = titles[0].region
            scroll = panel.query_one(KleaScroll)
            body_region = scroll.region
            gap = body_region.y - (title_region.y + title_region.height)

            first_text = next(
                child
                for child in scroll.children
                if type(child).__name__ == "SelectableStatic"
            )
            text_region = first_text.region
            rendered = getattr(first_text, "renderable", None)
            if rendered is None:
                rendered = first_text.render()
            rendered_text = (
                rendered.plain if hasattr(rendered, "plain") else str(rendered)
            )

        assert gap == 1, (
            f"expected exactly one blank row between the tool execution heading "
            f"({title_region!r}) and its body ({body_region!r}), got {gap}"
        )
        assert text_region.y == body_region.y, (
            f"the tool execution body must start on the KleaScroll's own top "
            f"row ({body_region!r}), got {text_region!r}"
        )
        assert "find_files" in str(rendered_text), (  # type: ignore[unsupported-operator]
            f"the tool execution body must name the calling tool, got {rendered_text!r}"
        )
        assert "**" not in str(rendered_text), (  # type: ignore[unsupported-operator]
            f"the tool execution body must not render markdown asterisks, got "
            f"{rendered_text!r}"
        )

    async def test_bare_collapsible_body_is_separated_from_its_title(self) -> None:
        """A bare Collapsible keeps one blank row between title and body."""
        from klea_utils.ui.tui.app import KleaTuiApp
        from textual.app import App
        from textual.widgets import Collapsible, Static

        class _Harness(App):
            CSS = KleaTuiApp.CSS

            def compose(self):
                yield Collapsible(Static("body"), title="Title", collapsed=False)

        app = _Harness()
        async with app.run_test(size=(120, 40)) as pilot:
            await pilot.pause()
            collapsible = app.query_one(Collapsible)
            title_region = collapsible.query_one("CollapsibleTitle").region
            contents = collapsible.query_one("Contents")
            body_region = contents.query_one(Static).region
            gap = body_region.y - (title_region.y + title_region.height)

        assert gap == 1, (
            f"expected exactly one blank row between the collapsible title "
            f"({title_region!r}) and its body ({body_region!r}), got {gap}"
        )

    def test_live_emitter_keeps_the_goal_on_its_own_line_untruncated(self) -> None:
        """The live plan emitter puts the full goal on a second line.

        The heading comes from the real emitter
        (:meth:`klea_agent.schemas.PlanSchema.status_heading`), the same call the
        Planner, the Evaluator and the tool caller make.  This pins, as a
        regression guard, the two-line, untruncated contract the panel renders:
        the first assertion (``"\nGoal: " in heading``) checks that a newline
        precedes the marker, and the second (the whole goal is present verbatim)
        that the goal is not clipped.
        """
        from klea_agent.schemas import PlanSchema, StepSchema

        steps = [
            StepSchema.model_construct(
                step_number=1, kind="tool", status="done", summary="first"
            ),
            StepSchema.model_construct(
                step_number=2, kind="tool", status="running", summary="second"
            ),
        ]
        plan = PlanSchema.model_construct(step_list=steps, status="running")
        goal = (
            "Validate that the live plan status heading renders the entire "
            "goal on its own line inside the status pane at 120 and 80 "
            "columns, even when the goal is long enough that the heading "
            "must wrap across several rows of the terminal window."
        )
        heading = plan.status_heading(goal=goal)

        assert "\nGoal: " in heading, (
            f"the goal must start on its own line: {heading!r}"
        )
        flattened = "".join(heading.split())
        assert "".join(f"Goal: {goal}".split()) in flattened, (
            f"the full goal must be present untruncated: {heading!r}"
        )

    async def test_mounted_status_panel_parses_its_default_css(self) -> None:
        """Mounting the real StatusPanel parses DEFAULT_CSS without error."""
        from klea_utils.ui.tui.components.status_panel import StatusPanel
        from textual.app import App

        class _Harness(App):
            def compose(self):
                yield StatusPanel()

        app = _Harness()
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            assert app.query_one(StatusPanel).is_mounted

    async def test_pre_line_white_space_raises_a_stylesheet_parse_error(self) -> None:
        """``white-space: pre-line`` is invalid Textual CSS and must be rejected.

        This is the crash the user hit: the property is not part of Textual's
        CSS vocabulary, so the stylesheet parser refuses it instead of silently
        collapsing the heading's two lines.
        """
        import pytest
        from textual.app import App
        from textual.css.stylesheet import StylesheetParseError

        class _BadCssApp(App):
            CSS = "Static { white-space: pre-line; }"

        # The parse may happen when the app is constructed or when it starts;
        # cover both so the regression is pinned wherever Textual parses it.
        with pytest.raises(StylesheetParseError):
            bad_app = _BadCssApp()
            async with bad_app.run_test(size=(80, 10)) as pilot:
                await pilot.pause()

    async def test_heading_puts_the_full_goal_on_its_own_line(self) -> None:
        """The plan heading renders the metrics line then the whole goal line."""
        from klea_utils.ui.tui.components.status_panel import StatusPanel
        from textual.app import App

        goal = "x" * 200
        state = {
            "state_sections": {
                "plan": {
                    "heading": "Plan (1/2, 50%)\nGoal: " + goal,
                    "display": "step one\nstep two",
                    "preformatted": True,
                }
            }
        }

        class _Harness(App):
            def compose(self):
                yield StatusPanel()

        app = _Harness()
        async with app.run_test(size=(80, 30)) as pilot:
            await pilot.pause()
            panel = app.query_one(StatusPanel)
            await panel.set_state(state)
            panel.refresh(layout=True)
            await pilot.pause()
            await pilot.pause()

            titles = [
                widget
                for widget in app.query("*")
                if type(widget).__name__ == "CollapsibleTitle"
            ]
            assert titles, "the plan section's CollapsibleTitle should be mounted"

            title = titles[0]
            lines = [title.render_line(row).text for row in range(title.size.height)]
            assert len(lines) >= 2, f"expected a two-line heading, got {lines!r}"

            # The metrics share no line with the goal: it is its own first line.
            assert "Plan (1/2, 50%)" in lines[0]
            assert "Goal: " not in lines[0]

            # The goal rides on the following lines, in full and untruncated.
            # The heading wraps a long goal across extra lines, so join the
            # rendered remainder before checking the whole goal is present.
            # Textual wraps at the space after "Goal:", so that separator can
            # drop out of the rendered rows; compare with all whitespace
            # removed so a clipped goal still fails the assertion.
            rendered_goal = "".join("".join(lines[1:]).split())
            expected_goal = "".join(("Goal: " + goal).split())
            assert expected_goal in rendered_goal, (
                "the full goal text should render across the wrapped lines"
            )
