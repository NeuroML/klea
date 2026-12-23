#!/usr/bin/env python3
"""
Regression tests for TUI chat-deletion refusal reporting.

File: tests/ui/tui/test_delete_chat_regression.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

import asyncio
from typing import Any

from klea_utils.ui.client import DeleteChatResult
from klea_utils.ui.state import chats


async def _settle(pilot: Any, app: Any) -> None:
    """Let queued UI work and background delete workers finish."""
    await pilot.pause()
    for _ in range(10):
        await asyncio.sleep(0)
    await pilot.pause()
    _ = app


async def test_tui_delete_inactive_chat_reports_generic_failure(
    fake_backend, make_app, monkeypatch
):
    """A generic server failure must not be reported as an active run."""
    app = make_app(user_id="u1", chat_id="c1")
    notes: list[str] = []

    async def _fail(server_url, user_id, chat_id, *, client_id=""):
        return DeleteChatResult(False, "failed")

    async with app.run_test() as pilot:
        await _settle(pilot, app)
        monkeypatch.setattr("klea_utils.ui.client.delete_chat_on_server", _fail)
        monkeypatch.setattr(
            app, "notify", lambda message, **kwargs: notes.append(str(message))
        )
        app._delete_chat("c1")
        await _settle(pilot, app)
        assert any("Failed to delete chat 'c1'." in note for note in notes)
        assert not any("active run" in note for note in notes)
        assert "u1:c1" in chats
        assert app.ctx.chat_id == "c1"


async def test_tui_delete_active_run_refusal_warns_and_retains_chat(
    fake_backend, make_app, monkeypatch
):
    """An active-run refusal from the server warns and keeps the chat."""
    app = make_app(user_id="u1", chat_id="c1")
    notes: list[str] = []

    async def _refuse(server_url, user_id, chat_id, *, client_id=""):
        return DeleteChatResult(False, "active_run")

    async with app.run_test() as pilot:
        await _settle(pilot, app)
        monkeypatch.setattr("klea_utils.ui.client.delete_chat_on_server", _refuse)
        monkeypatch.setattr(
            app, "notify", lambda message, **kwargs: notes.append(str(message))
        )
        app._delete_chat("c1")
        await _settle(pilot, app)
        assert any(
            "This chat has an active run. Stop it before deleting." in note
            for note in notes
        )
        assert "u1:c1" in chats
        assert app.ctx.chat_id == "c1"
