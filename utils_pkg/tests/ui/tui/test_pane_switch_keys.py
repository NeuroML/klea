#!/usr/bin/env python3
"""
Regression tests for the Ctrl+T transcript-inspector pane switch.

The pane switch is bound to ``ctrl+t`` on
:class:`~klea_utils.ui.tui.app.KleaTuiApp`.

Earlier revisions bound the toggle to ``ctrl+i`` and, because a terminal sends
Ctrl+I as the Tab key (0x09), also to ``tab`` on the screen.  That made Ctrl+I
indistinguishable from Tab and stole Tab from focus navigation and ``/``
command completion, so the toggle now uses ``ctrl+t``: neither ``tab`` nor
``ctrl+i`` may toggle the pane.  The explanation is kept here on purpose -- a
synthetic ``pilot.press("ctrl+i")`` alone never exercises the 0x09 key path,
which is how the original binding was silently dropped before.

Tab is still an ordinary focus-navigation / completion key and those
behaviours are pinned here as well.

File: tests/ui/tui/test_pane_switch_keys.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

from klea_utils.ui.tui.app import KleaTuiApp, KleaTuiScreen
from klea_utils.ui.tui.components.input import QueryTextArea
from textual.binding import Binding

# Actions that used to flip the chat panel between transcript and inspector.
_TOGGLE_ACTIONS = {"toggle_view", "toggle_view_or_focus"}


def _binding_items(cls: type) -> list[Binding]:
    """Return the ``Binding`` entries on *cls*, skipping tuple-style ones."""
    return [
        binding
        for binding in getattr(cls, "BINDINGS", [])
        if isinstance(binding, Binding)
    ]


def _bindings_by_key(cls: type) -> dict[str, list[Binding]]:
    """Map every key string on *cls* to the bindings that use it."""
    result: dict[str, list[Binding]] = {}
    for binding in _binding_items(cls):
        for part in str(binding.key).split(","):
            key = part.strip()
            if key:
                result.setdefault(key, []).append(binding)
    return result


async def _settle(pilot, app) -> None:
    """Let the run worker(s) finish and the UI repaint."""
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def test_app_binds_ctrl_t_to_the_pane_switch() -> None:
    """Ctrl+T is bound at the app level to the transcript/inspector toggle."""
    bindings = _bindings_by_key(KleaTuiApp)

    assert "ctrl+t" in bindings, "the pane switch must be bound to ctrl+t"
    binding = bindings["ctrl+t"][0]
    assert binding.action == "toggle_view"
    assert "Inspector" in str(binding.description)


def test_tab_and_ctrl_i_do_not_toggle_the_pane() -> None:
    """Neither Tab (0x09, what Ctrl+I arrives as) nor Ctrl+I flips the view."""
    for cls in (KleaTuiApp, KleaTuiScreen):
        bindings = _bindings_by_key(cls)
        for key in ("tab", "ctrl+i"):
            for binding in bindings.get(key, []):
                assert binding.action not in _TOGGLE_ACTIONS, (
                    f"{cls.__name__} still maps {key!r} to "
                    f"{binding.action!r}; the pane switch must be ctrl+t only"
                )


async def test_ctrl_t_toggles_transcript_and_inspector(fake_backend, make_app):
    """Ctrl+T flips the chat panel between transcript and inspector."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        screen = app.screen
        inspector = screen.query_one("#inspector")
        transcript = screen.query_one("#transcript")
        assert inspector.display is False
        assert transcript.display is True

        await pilot.press("ctrl+t")
        await pilot.pause()
        assert inspector.display is True
        assert transcript.display is False

        await pilot.press("ctrl+t")
        await pilot.pause()
        assert inspector.display is False
        assert transcript.display is True


async def test_tab_no_longer_switches_the_pane(fake_backend, make_app):
    """Tab is focus navigation again; it no longer flips the chat pane."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        screen = app.screen
        inspector = screen.query_one("#inspector")
        transcript = screen.query_one("#transcript")
        assert inspector.display is False
        assert transcript.display is True

        field = screen.query_one("#query-input", QueryTextArea)
        field.focus()
        field.text = ""
        focused_before = app.focused

        await pilot.press("tab")
        await pilot.pause()

        # Focus moved and the pane stayed on the transcript.
        assert inspector.display is False
        assert transcript.display is True
        assert app.focused is not None
        assert app.focused is not focused_before


async def test_tab_still_completes_a_slash_command(fake_backend, make_app):
    """The composer still consumes Tab for '/'-completion."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        screen = app.screen
        field = screen.query_one("#query-input", QueryTextArea)
        field.focus()
        field.text = "/hel"

        await pilot.press("tab")
        await pilot.pause()

        assert field.text == "/help "
        assert field.cursor_position == len(field.text)
        # Completion consumed Tab, and Tab never switches the pane anyway.
        assert screen.query_one("#inspector").display is False


async def test_tab_keeps_focus_navigation_outside_the_composer(fake_backend, make_app):
    """Tab still traverses focus when the composer is not focused."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        screen = app.screen
        inspector = screen.query_one("#inspector")

        field = screen.query_one("#query-input", QueryTextArea)
        field.blur()
        await pilot.pause()

        await pilot.press("tab")
        await pilot.pause()

        # Tab moved focus and did not switch the pane.
        assert app.focused is not None
        assert inspector.display is False
