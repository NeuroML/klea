# Copyright (C) 2025 Ankur Sinha
# Author: Ankur Sinha <sanjay.ankur@gmail.com>
#
# SPDX-License-Identifier: MIT
"""Tests for the slash-command completion attached by ``commands.attach_autocomplete``.

The tests drive the component through the simulated user provided by the
``utils_user`` fixture, so no real browser is involved.

``UserInteraction.trigger("keydown.tab")`` dispatches the *Python* listener that
was registered with ``element.on(...)`` and therefore bypasses the JavaScript
``js_handler`` guarding the browser-side behaviour.  As a consequence:

* the modifier-key guard (shift/alt/ctrl/meta + Tab) and ``event.preventDefault()``
  live in JavaScript and can only be reviewed in the source, not asserted here;
* the caret placement is performed by JavaScript as well.  ``ui.run_javascript``
  is stubbed out below (the simulation only answers JavaScript calls matching a
  registered rule), so the caret position after completion is *not* asserted;
  in a real browser the caret is moved to the end of the completed text.

What is asserted is the pure Python behaviour: a unique ``/prefix`` is replaced
by the full command name plus a trailing space, while input that is not a
candidate (no leading slash, or already containing a space) is left untouched.
"""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from klea_utils.ui.web.nicegui.components import commands
from nicegui import ui
from nicegui.testing import User

PAGE_PATH = "/command-completion"
"""Path of the throw-away page these tests drive."""

TAB_EVENT = "keydown.tab"
"""Event name understood by ``UserInteraction.trigger``."""


class _AwaitableNoop:
    """Awaitable no-op returned by the stubbed ``ui.run_javascript``.

    The completion handler may or may not await the result of
    ``ui.run_javascript``.  This object supports both cases and, unlike a
    coroutine, does not emit a "coroutine was never awaited" warning when the
    result is discarded.
    """

    def __await__(self) -> Any:
        return iter(())


@ui.page(PAGE_PATH)
def _completion_page() -> None:
    """Minimal page: a textarea plus the (hidden) suggestion list of the component."""
    catalogue = commands.client_commands()
    assert catalogue, "command completion needs a non-empty client command catalogue"
    context = types.SimpleNamespace(command_catalogue=catalogue)
    suggestions = ui.column().classes("hidden")
    text_area = ui.textarea()
    commands.attach_autocomplete(context, text_area, suggestions)


def _stub_run_javascript(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Replace ``ui.run_javascript`` so the caret placement cannot block the test."""
    calls: list[str] = []

    def fake_run_javascript(code: str, *args: Any, **kwargs: Any) -> _AwaitableNoop:
        calls.append(code)
        return _AwaitableNoop()

    monkeypatch.setattr(commands.ui, "run_javascript", fake_run_javascript)
    return calls


async def _open_page(
    utils_user: User, monkeypatch: pytest.MonkeyPatch
) -> tuple[ui.textarea, list[str]]:
    """Open the completion page and return its textarea plus the stubbed JS calls."""
    calls = _stub_run_javascript(monkeypatch)
    await utils_user.open(PAGE_PATH)
    text_area = next(iter(utils_user.find(ui.textarea).elements))
    return text_area, calls


async def _press_tab(utils_user: User, text_area: ui.textarea, value: str) -> str:
    """Put ``value`` into the textarea, press Tab and return the resulting value."""
    text_area.value = value
    utils_user.find(ui.textarea).trigger(TAB_EVENT)
    await asyncio.sleep(0.1)  # allow a scheduled (async) handler to run
    return text_area.value


async def test_tab_completes_unique_prefix(
    utils_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A unique ``/prefix`` is completed to the full command name plus a space."""
    text_area, _ = await _open_page(utils_user, monkeypatch)

    # the caret placement is issued from Python via ui.run_javascript (stubbed above),
    # but its effect on the browser caret is not observable in-process
    assert await _press_tab(utils_user, text_area, "/he") == "/help "


async def test_tab_leaves_input_without_slash_untouched(
    utils_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Input that does not start with a slash is not a command and stays unchanged."""
    text_area, _ = await _open_page(utils_user, monkeypatch)

    assert await _press_tab(utils_user, text_area, "hi") == "hi"


async def test_tab_leaves_input_with_space_untouched(
    utils_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Once the user typed a space, completion must not interfere with the arguments."""
    text_area, _ = await _open_page(utils_user, monkeypatch)

    assert await _press_tab(utils_user, text_area, "/help x") == "/help x"
