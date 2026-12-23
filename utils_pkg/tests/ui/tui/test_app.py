#!/usr/bin/env python3
"""
Pilot tests for the shared Textual TUI app.

Each test drives the real :class:`KleaTuiApp` in-process with Textual's
``run_test()`` pilot against a :class:`FakeBackend` (scripted
``stream_events`` + catalogue), covering streaming, turn status, Stop/Retry,
the inspector/status panes, session commands and HITL.

File: tests/ui/tui/test_app.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import pytest
from klea_utils.client_context import ClientContext
from klea_utils.ui.state import chats, ensure_chat
from klea_utils.ui.tui.components.commands import CommandSuggestions
from klea_utils.ui.tui.components.confirm import ExitConfirm
from klea_utils.ui.tui.components.credentials_dialog import CredentialsDialog
from klea_utils.ui.tui.components.hitl import HitlPanel, PermissionPanel
from klea_utils.ui.tui.components.input import QueryInput
from klea_utils.ui.tui.components.model_dialog import ModelDialog
from klea_utils.ui.tui.components.selectable import SelectableStatic
from klea_utils.ui.tui.components.sessions import (
    SessionDelete,
    SessionPicker,
    SessionRename,
)
from klea_utils.ui.tui.components.state_edit import StateEditPanel
from klea_utils.ui.tui.components.transcript import MessageBlock, Transcript
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.selection import Selection
from textual.widgets import (
    Button,
    Collapsible,
    Input,
    Label,
    ListView,
    RadioButton,
    Select,
    Static,
    TextArea,
)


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


def _chat() -> Any:
    """Return the active test chat's data dict."""
    return chats[":test-chat"]


async def _submit(pilot, app, text: str) -> None:
    """Type *text* into the input and press Enter."""
    field = app.screen.query_one("#query-input", TextArea)
    field.focus()
    field.text = text
    await pilot.press("enter")


async def _settle(pilot, app) -> None:
    """Let the run worker(s) finish and the UI repaint."""
    await pilot.pause()
    await app.workers.wait_for_complete()
    await pilot.pause()


def _write_stores_config(tmp_path: Path, name: str = "stores.json") -> Path:
    """Write a schema-valid stores configuration with one BM25 store."""
    config = tmp_path / name
    config.write_text(
        json.dumps(
            {
                "domains": {
                    "docs": {
                        "description": "documents about docs",
                        "bm25_stores": [
                            {
                                "name": "docs-bm25",
                                "path": str(tmp_path / "corpus.pkl"),
                            }
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    return config


async def test_tab_completes_a_slash_command(fake_backend, make_app):
    """Tab expands a bare ``/prefix`` to the full command plus a space."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        field = app.screen.query_one("#query-input", TextArea)
        field.focus()
        field.text = "/hel"
        await pilot.press("tab")
        await pilot.pause()

        assert field.text == "/help "
        assert field.cursor_position == len(field.text)


async def test_tab_leaves_unmatched_input_unchanged(fake_backend, make_app):
    """Tab does not rewrite plain text or a ``/prefix`` that matches nothing."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        field = app.screen.query_one("#query-input", TextArea)

        field.focus()
        field.text = "hi"
        await pilot.press("tab")
        await pilot.pause()
        assert field.text == "hi"

        field.focus()
        field.text = "/zzz"
        await pilot.press("tab")
        await pilot.pause()
        assert field.text == "/zzz"


async def test_streaming_renders_progress_and_complete(fake_backend, make_app):
    """A query streams progress then renders the final message."""
    fake_backend.scripts = [
        [
            {"type": "progress", "node": "n", "data": {"heading": "Working"}},
            {"type": "complete", "message_for_user": "the answer"},
        ]
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    texts = [message["text"] for message in _chat()["messages"]]
    assert texts[0] == "hi"
    assert "the answer" in texts
    assert _chat()["turn_status"]["kind"] == "idle"


async def test_query_sends_client_context(fake_backend, make_app):
    """The active client context rides every query as a request extra."""
    client_context = ClientContext(cwd="/tmp/project", env={"A": "1"})
    app = make_app(client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["extra"] == {
        "client_context": client_context.model_dump()
    }


async def test_retry_resends_client_context(fake_backend, make_app):
    """A retry/resume also carries the current client context."""
    client_context = ClientContext(cwd="/tmp/project")
    fake_backend.scripts = [
        [{"type": "error", "message": "boom", "resumable": True}],
        [{"type": "complete", "message_for_user": "recovered"}],
    ]
    app = make_app(client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        await pilot.press("ctrl+r")
        await _settle(pilot, app)

    assert [call["extra"] for call in fake_backend.calls] == [
        {"client_context": client_context.model_dump()},
        {"client_context": client_context.model_dump()},
    ]
    assert fake_backend.calls[-1]["resume"] is True


async def test_no_client_context_sends_no_extra(fake_backend, make_app):
    """Without a context the request carries no extra fields."""
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["extra"] is None


async def test_stores_command_rides_the_query_payload(
    fake_backend, make_app, tmp_path: Path
):
    """A ``/stores`` selection is merged into the outgoing request extra."""
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    expected = str(Path(os.path.abspath(config)))
    client_context = ClientContext(cwd="/tmp/project")
    # A real user id: ``_handle_stores`` refuses an empty chat identity.
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["stores_config"] == expected
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    extra = fake_backend.calls[-1]["extra"]
    assert extra["client_context"]["stores_config"] == expected
    # The merge works on a copy: the shared base context is left untouched.
    assert app.ctx.client_context.stores_config is None


async def test_stores_clear_sends_none_in_payload(
    fake_backend, make_app, tmp_path: Path
):
    """``/stores clear`` sends ``stores_config=None`` and keeps the context."""
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    expected = str(Path(os.path.abspath(config)))
    client_context = ClientContext(cwd="/tmp/project")
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        # Seed non-vacuously: the selection must have landed first.
        assert chat["stores_config"] == expected
        await _submit(pilot, app, "/stores clear")
        await _settle(pilot, app)
        assert chat["stores_config"] is None
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    extra = fake_backend.calls[-1]["extra"]
    assert extra["client_context"]["stores_config"] is None
    # The base context still makes the payload non-empty.
    assert extra["client_context"]["cwd"] == "/tmp/project"


async def test_stores_slot_without_base_context_sends_no_extra(
    fake_backend, make_app, tmp_path: Path
):
    """A stores selection alone does not conjure a client-context payload."""
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    app = make_app(user_id="stores-user")
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["stores_config"] == str(Path(os.path.abspath(config)))
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["extra"] is None


async def test_retry_resends_stores_config(fake_backend, make_app, tmp_path: Path):
    """A retry/resume carries the same ``stores_config`` selection."""
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    expected = str(Path(os.path.abspath(config)))
    client_context = ClientContext(cwd="/tmp/project")
    fake_backend.scripts = [
        [{"type": "error", "message": "boom", "resumable": True}],
        [{"type": "complete", "message_for_user": "recovered"}],
    ]
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["stores_config"] == expected
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        await pilot.press("ctrl+r")
        await _settle(pilot, app)

    extras = [call["extra"] for call in fake_backend.calls]
    assert len(extras) == 2
    assert all(extra["client_context"]["stores_config"] == expected for extra in extras)
    assert fake_backend.calls[-1]["resume"] is True


async def test_stores_remove_sends_disabled_store_in_payload(
    fake_backend, make_app, tmp_path: Path
):
    """A removed store rides the outgoing request's ``client_context``."""
    config = _write_stores_config(tmp_path)
    expected_path = str(Path(os.path.abspath(config)))
    client_context = ClientContext(cwd="/tmp/project")
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["stores_config"] == expected_path
        await _submit(pilot, app, "/stores remove docs-bm25")
        await _settle(pilot, app)
        assert chat["disabled_stores"] == ["docs/docs-bm25"]
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    extra = fake_backend.calls[-1]["extra"]
    assert extra["client_context"]["stores_config"] == expected_path
    assert extra["client_context"]["disabled_stores"] == ["docs/docs-bm25"]
    assert app.ctx.client_context.disabled_stores == []
    assert app.ctx.client_context.stores_config is None


async def test_stores_clear_sends_empty_disabled_stores(
    fake_backend, make_app, tmp_path: Path
):
    """``/stores clear`` resets the disabled list on the next query."""
    config = _write_stores_config(tmp_path)
    client_context = ClientContext(cwd="/tmp/project")
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        await _submit(pilot, app, "/stores remove docs/docs-bm25")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["disabled_stores"] == ["docs/docs-bm25"]
        await _submit(pilot, app, "/stores clear")
        await _settle(pilot, app)
        assert chat["disabled_stores"] == []
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    extra = fake_backend.calls[-1]["extra"]
    assert extra["client_context"]["stores_config"] is None
    assert extra["client_context"]["disabled_stores"] == []
    assert extra["client_context"]["cwd"] == "/tmp/project"
    assert app.ctx.client_context.disabled_stores == []


async def test_stores_new_path_resets_disabled_stores(
    fake_backend, make_app, tmp_path: Path
):
    """A new stores file clears removals from the previous file."""
    first = _write_stores_config(tmp_path, "first.json")
    second = _write_stores_config(tmp_path, "second.json")
    expected = str(Path(os.path.abspath(second)))
    client_context = ClientContext(cwd="/tmp/project")
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {first}")
        await _settle(pilot, app)
        await _submit(pilot, app, "/stores remove docs/docs-bm25")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["disabled_stores"] == ["docs/docs-bm25"]
        await _submit(pilot, app, f"/stores {second}")
        await _settle(pilot, app)
        assert chat["disabled_stores"] == []
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    extra = fake_backend.calls[-1]["extra"]
    assert extra["client_context"]["stores_config"] == expected
    assert extra["client_context"]["disabled_stores"] == []
    assert app.ctx.client_context.disabled_stores == []


async def test_retry_resends_disabled_stores(fake_backend, make_app, tmp_path: Path):
    """A retry/resume resends the same disabled-store set."""
    config = _write_stores_config(tmp_path)
    expected = str(Path(os.path.abspath(config)))
    client_context = ClientContext(cwd="/tmp/project")
    fake_backend.scripts = [
        [{"type": "error", "message": "boom", "resumable": True}],
        [{"type": "complete", "message_for_user": "recovered"}],
    ]
    app = make_app(user_id="stores-user", client_context=client_context)
    async with app.run_test() as pilot:
        await _submit(pilot, app, f"/stores {config}")
        await _settle(pilot, app)
        await _submit(pilot, app, "/stores remove docs/docs-bm25")
        await _settle(pilot, app)
        chat = ensure_chat(app.ctx.user_id, app.ctx.chat_id)
        assert chat["disabled_stores"] == ["docs/docs-bm25"]
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        await pilot.press("ctrl+r")
        await _settle(pilot, app)

    extras = [call["extra"] for call in fake_backend.calls]
    assert len(extras) == 2
    assert all(extra["client_context"]["stores_config"] == expected for extra in extras)
    assert all(
        extra["client_context"]["disabled_stores"] == ["docs/docs-bm25"]
        for extra in extras
    )
    assert fake_backend.calls[-1]["resume"] is True
    assert app.ctx.client_context.disabled_stores == []
    assert app.ctx.client_context.stores_config is None


@pytest.mark.parametrize("stop_key", ["ctrl+g"])
async def test_stop_keys_cancel_the_run(fake_backend, make_app, monkeypatch, stop_key):
    """Ctrl+g cancels the run."""
    cancelled: list[bool] = []

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "Working hard"}}
        await asyncio.Event().wait()  # never completes until cancelled

    async def _cancel(*args, **kwargs):
        cancelled.append(True)
        return True

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    monkeypatch.setattr("klea_utils.api.sse.request_cancel", _cancel)

    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await pilot.press(stop_key)
        await _settle(pilot, app)

    assert _chat()["turn_status"]["kind"] == "stopped"
    assert cancelled


async def test_stop_mid_tool_round_shows_running_calls(
    fake_backend, make_app, monkeypatch
):
    """Stop during a tool round shows a block for each call left running."""
    from klea_utils.ui.stream_events import STOPPED_TOOL_NOTE

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {
            "type": "state",
            "node": "Running tools",
            "data": {
                "heading": "Tool Execution",
                "key": "Running tools",
                "display": "- **Run command**: running",
                "details": {
                    "running_calls": [
                        {
                            "tool": "run_command",
                            "title": "Run command",
                            "call": 'run_command(command="sleep 40")',
                        }
                    ]
                },
            },
        }
        await asyncio.Event().wait()  # never completes until cancelled

    async def _cancel(*args, **kwargs):
        return True

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    monkeypatch.setattr("klea_utils.api.sse.request_cancel", _cancel)

    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await pilot.press("ctrl+g")
        await _settle(pilot, app)
        blocks = list(app.screen.query(MessageBlock))

    assert _chat()["turn_status"]["kind"] == "stopped"
    tool = _chat()["messages"][-1]
    assert tool["role"] == "tool"
    assert tool["is_error"] is True
    assert STOPPED_TOOL_NOTE in tool["data"]
    # The block is on screen too (the user turn plus the tool block).
    assert len(blocks) == 2


async def test_ctrl_c_without_selection_does_not_stop(
    fake_backend, make_app, monkeypatch
):
    """Ctrl+C is copy-only; with no selection the run keeps streaming."""
    cancelled: list[bool] = []

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "Working hard"}}
        await asyncio.Event().wait()  # never completes until cancelled

    async def _cancel(*args, **kwargs):
        cancelled.append(True)
        return True

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    monkeypatch.setattr("klea_utils.api.sse.request_cancel", _cancel)

    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        assert app._streaming

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert app._streaming
        assert not cancelled

        await pilot.press("ctrl+g")
        await _settle(pilot, app)

    assert cancelled


async def test_send_during_a_run_preserves_input_and_warns(
    fake_backend, make_app, monkeypatch
):
    """Enter during a run keeps the typed text, warns, and sends nothing."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "Working hard"}}
        await asyncio.Event().wait()  # never completes until cancelled

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)

    app = make_app()
    notes: list[str] = []

    def _capture(message, **kwargs):
        notes.append(str(message))

    monkeypatch.setattr(app, "notify", _capture)

    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        assert app._streaming

        calls_before = len(fake_backend.calls)
        field = app.screen.query_one("#query-input", TextArea)
        field.focus()
        field.text = "second query"
        await pilot.press("enter")
        await pilot.pause()

        # The refused send keeps the composed text, warns, and dispatches no
        # second stream while the first run is still in progress.
        assert field.text == "second query"
        assert any("A run is already in progress" in note for note in notes)
        assert len(fake_backend.calls) == calls_before

        app._worker.cancel()
        await pilot.pause()


async def test_retry_resumes_without_duplicating_the_turn(fake_backend, make_app):
    """Retry resumes the failed run and does not re-append the user turn."""
    fake_backend.scripts = [
        [{"type": "error", "message": "boom", "resumable": True}],
        [{"type": "complete", "message_for_user": "recovered"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        await pilot.press("ctrl+r")
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["resume"] is True
    texts = [message["text"] for message in _chat()["messages"]]
    assert texts.count("hi") == 1
    assert "recovered" in texts


async def test_interrupt_opens_panel_and_resumes(fake_backend, make_app):
    """A review interrupt opens the panel; the answer resumes the same run."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "question": "Approve?",
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {"decision": "approve"}
    assert fake_backend.calls[-1]["interrupt_id"] == "i1"
    texts = [message["text"] for message in _chat()["messages"]]
    assert any("Continue" in text for text in texts)


async def test_tui_registers_and_releases_presence(fake_backend, make_app, monkeypatch):
    """Startup registers presence; heartbeat and exit reuse the client id."""
    app = make_app(user_id="u1", chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        client_id = app._client_id
        assert client_id
        assert {"chat_id": "c1", "client_id": client_id} in (
            fake_backend.presence_registered
        )
        await app._heartbeat_presence()
        assert fake_backend.presence_heartbeats[-1] == {
            "chat_id": "c1",
            "client_id": client_id,
        }
        # Avoid actually stopping the app while still exercising the release.
        monkeypatch.setattr(app, "exit", lambda: None)
        await app._exit_after_stop()
        assert fake_backend.presence_released[-1] == {"client_id": client_id}


async def test_tui_load_chat_registers_presence_for_new_chat(fake_backend, make_app):
    """Switching chats registers presence for the new chat, same client id."""
    app = make_app(user_id="u1", chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        client_id = app._client_id
        before = len(fake_backend.presence_registered)
        await app.load_chat("c2")
        assert fake_backend.presence_registered[before:] == [
            {"chat_id": "c2", "client_id": client_id}
        ]


async def test_tui_delete_refused_when_chat_open_elsewhere(
    fake_backend, make_app, monkeypatch
):
    """Deleting a chat open elsewhere warns and leaves local state intact."""
    app = make_app(user_id="u1", chat_id="c1")
    notes: list[str] = []

    async def _refuse(server_url, user_id, chat_id, *, client_id=""):
        from klea_utils.ui.client import DeleteChatResult

        return DeleteChatResult(False, "open_elsewhere")

    monkeypatch.setattr("klea_utils.ui.client.delete_chat_on_server", _refuse)
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        monkeypatch.setattr(
            app, "notify", lambda message, **kwargs: notes.append(str(message))
        )
        chats["u1:c1"]["open_elsewhere"] = True
        app._delete_chat("c1")
        await _settle(pilot, app)
        assert "u1:c1" in chats
        assert app.ctx.chat_id == "c1"
        assert any("open in another session" in note for note in notes)


async def test_review_interrupt_panel_shows_footer_bar_and_plan_entries(
    fake_backend, make_app
):
    """The review ask mounts a footer-only bar plus plan transcript entries."""
    from klea_utils.ui.tui.components.input import QueryTextArea

    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "headline": "Approve this plan (2 steps)",
                    "question": "Approve, request changes, or cancel.",
                    "sections": [
                        {
                            "title": "Plan",
                            "body": "[ ] Step 1: fetch\n[ ] Step 2: write",
                        }
                    ],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(HitlPanel)
        # The review ask mounts only the footer action bar: the feedback field
        # and the Continue / Revise / Cancel buttons.
        assert panel.has_class("hitl-review-bar")
        assert panel.query_one("#hitl-feedback", QueryTextArea)
        assert panel.query_one("#hitl-approve", Button)
        assert panel.query_one("#hitl-revise", Button)
        assert panel.query_one("#hitl-cancel", Button)
        # The old headline / question / section widgets no longer exist.
        assert not panel.query("#hitl-headline")
        assert not panel.query("#hitl-question")
        assert not panel.query(".hitl-section")
        assert not panel.query(Collapsible)
        # The headline and each section ride in the transcript, one plan entry
        # per headline plus section.
        plans = [
            message for message in _chat()["messages"] if message["role"] == "plan"
        ]
        assert [message["header"] for message in plans] == ["", "Plan"]
        assert "Approve this plan" in plans[0]["text"]
        assert "Step 1: fetch" in plans[1]["text"]
        assert len(app.screen.query(".message-plan")) == 2
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)


async def test_review_panel_with_long_section_scrolls(fake_backend, make_app):
    """A long review section is clipped inside its plan transcript entry."""
    long_plan = "\n".join(f"step {i}: do the thing" for i in range(60))
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "headline": "Approve this plan (60 steps)",
                    "question": "Approve, request changes, or cancel.",
                    "sections": [{"title": "Plan", "body": long_plan}],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(HitlPanel)
        blocks = list(app.screen.query(".message-plan"))
        # The headline entry plus the long section entry.
        assert len(blocks) == 2
        # The section body is clipped inside its own entry and can be
        # expanded, while the review bar stays fully visible.
        section_block = blocks[1]
        scroll = section_block.query_one(".message-scroll")
        assert scroll.max_scroll_y > 0
        assert section_block.query_one(".message-more").display
        assert panel.has_class("hitl-review-bar")
        footer = panel.query_one(".hitl-footer")
        assert footer.region.bottom <= panel.content_region.bottom
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {"decision": "approve"}


async def test_review_feedback_textarea_enter_is_inert_and_revise_submits(
    fake_backend, make_app
):
    """Enter in the feedback box submits nothing; Revise with feedback sends it."""
    from klea_utils.ui.tui.components.input import QueryTextArea

    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "sections": [{"title": "Plan", "body": "[ ] Step 1"}],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        feedback = app.screen.query_one("#hitl-feedback", QueryTextArea)
        feedback.focus()
        feedback.text = ""
        calls_before = len(fake_backend.calls)
        await pilot.press("enter")
        await pilot.pause()
        # Enter alone submits nothing: the fake backend records the key as
        # ``None`` on every call, so the observable check is that no new
        # call was appended, and the ask stays open.
        assert len(fake_backend.calls) == calls_before
        assert fake_backend.calls[-1]["interrupt_response"] is None
        assert app.screen.query_one(HitlPanel)
        # The button, not the key, submits the field's text.
        feedback.text = "line one"
        # `.text` posts a queued `TextArea.Changed`; let the panel's handler run
        # so the (initially disabled) Revise button is enabled before pressing.
        await pilot.pause()
        app.screen.query_one("#hitl-revise", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {
        "decision": "revise",
        "feedback": "line one",
    }


async def test_review_feedback_typing_does_not_open_command_suggestions(
    fake_backend, make_app
):
    """Typing in the HITL feedback field never opens the command suggestions."""
    from klea_utils.ui.tui.components.input import QueryTextArea

    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "sections": [{"title": "Plan", "body": "[ ] Step 1"}],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        suggestions = app.screen.query_one("#command-suggestions", CommandSuggestions)
        feedback = app.screen.query_one("#hitl-feedback", QueryTextArea)
        feedback.focus()
        await pilot.press("/", "m", "o", "d")
        await pilot.pause()
        # The feedback box is not the composer: no completion list appears.
        assert feedback.text == "/mod"
        assert suggestions.display is False
        assert not list(suggestions.options)

        # The guard is narrow: the composer still drives the completion list.
        app.screen.query_one("#query-input", QueryTextArea).text = "/m"
        await pilot.pause()
        assert suggestions.display is True


async def test_permission_interrupt_panel(fake_backend, make_app):
    """A permission ask opens the permission panel; Submit submits decisions."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "permission",
                    "requests": [
                        {
                            "kind": "outside",
                            "directory": "/tmp/x",
                            "tool": "read_file",
                            "confidence": "high",
                        },
                        {"kind": "sensitive", "path": "/home/u/.ssh/id_rsa"},
                    ],
                    "interrupt_id": "p1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(PermissionPanel)
        # The first request defaults to deny; allow it once instead.
        app.screen.query_one("#perm-0-once", RadioButton).value = True
        app.screen.query_one("#perm-submit", Button).press()
        await _settle(pilot, app)

    call = fake_backend.calls[-1]
    assert call["interrupt_id"] == "p1"
    assert call["interrupt_response"] == {
        "decisions": [
            {"key": "/tmp/x", "decision": "once"},
            {"key": "/home/u/.ssh/id_rsa", "decision": "deny"},
        ]
    }


async def test_permission_panel_shows_full_path_and_scope(fake_backend, make_app):
    """The permission panel shows the target path, scope and call context."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "permission",
                    "requests": [
                        {
                            "kind": "outside",
                            "tool": "read_file",
                            "argument": "path",
                            "path": "/tmp/x/file.txt",
                            "directory": "/tmp/x",
                            "argument_preview": "read /tmp/x/file.txt",
                            "confidence": "declared",
                            "source": "checkpaths:path",
                            "covered_paths": ["/tmp/x/file.txt", "/tmp/x/other.txt"],
                            "covered_paths_display": [
                                "/tmp/x/file.txt",
                                "/tmp/x/other.txt",
                            ],
                        }
                    ],
                    "interrupt_id": "p1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(PermissionPanel)
        texts = [str(widget.render()) for widget in panel.query(Static)]
        assert any("Outside project path: /tmp/x/file.txt" in text for text in texts)
        assert any("Session approval covers: /tmp/x" in text for text in texts)
        assert any("read /tmp/x/file.txt" in text for text in texts)
        assert any("Source: checkpaths:path" in text for text in texts)
        assert any("Covers:" in text for text in texts)
        assert any("/tmp/x/other.txt" in text for text in texts)
        app.screen.query_one("#perm-submit", Button).press()
        await _settle(pilot, app)


async def test_permission_panel_uses_bounded_path_preview(fake_backend, make_app):
    """A bounded path_display is used when the payload carries one."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "permission",
                    "requests": [
                        {
                            "kind": "outside",
                            "path": "/tmp/" + ("a" * 500) + "/file.txt",
                            "path_display": "/tmp/aaa... [500 chars omitted] .../file.txt",
                            "directory": "/tmp",
                            "confidence": "guess",
                        }
                    ],
                    "interrupt_id": "p1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(PermissionPanel)
        texts = [str(widget.render()) for widget in panel.query(Static)]
        assert any("chars omitted" in text for text in texts)
        app.screen.query_one("#perm-submit", Button).press()
        await _settle(pilot, app)


async def test_state_edit_panel_saves_edited_values(fake_backend, make_app):
    """The generic state editor edits path lists and text fields."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "state_edit",
                    "title": "Manage paths",
                    "description": "Session only",
                    "fields": [
                        {
                            "key": "allowed_dirs",
                            "label": "Allowed directories",
                            "kind": "path_list",
                            "value": ["/tmp/a", "/tmp/b"],
                            "addable": True,
                            "removable": True,
                        },
                        {
                            "key": "note",
                            "label": "Note",
                            "kind": "text",
                            "value": "old",
                        },
                    ],
                    "interrupt_id": "s1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(StateEditPanel)
        texts = [str(widget.render()) for widget in panel.query(SelectableStatic)]
        labels = [str(widget.render()) for widget in panel.query(Label)]
        assert any("Manage paths" in text for text in texts)
        assert any("Allowed directories" in text for text in texts)
        assert any("/tmp/a" in text for text in labels)

        panel.query_one("#add-allowed_dirs", Input).value = "/tmp/c"
        panel.query_one("#addbtn-allowed_dirs", Button).press()
        await _settle(pilot, app)
        panel.query_one("#state-allowed_dirs", ListView).index = 0
        panel.query_one("#rmbtn-allowed_dirs", Button).press()
        await _settle(pilot, app)
        panel.query_one("#state-save", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {
        "action": "save",
        "values": {"allowed_dirs": ["/tmp/b", "/tmp/c"], "note": "old"},
    }


async def test_permission_panel_with_many_requests_scrolls(fake_backend, make_app):
    """A permission ask with many paths scrolls so Submit stays reachable."""
    requests = [
        {
            "kind": "outside",
            "directory": f"/tmp/{i}",
            "tool": "read_file",
            "confidence": "high",
        }
        for i in range(20)
    ]
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "permission",
                    "requests": requests,
                    "interrupt_id": "p1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(PermissionPanel)
        panel = app.screen.query_one(PermissionPanel)
        region = panel.query_one("#perm-text")
        assert region.max_scroll_y > 0
        panel.query_one("#perm-submit", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_id"] == "p1"


async def test_pending_interrupt_represents_on_load(fake_backend, make_app):
    """A pending interrupt is re-presented on load (hydrated context)."""
    fake_backend.chat_context = {
        "context": {"mode": "general"},
        "pending_interrupt": {
            "kind": "review",
            "question": "Approve?",
            "interrupt_id": "i9",
        },
    }
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.query_one(HitlPanel)
        assert app.screen.query_one("#query-input-frame").display is False
        assert _chat()["turn_status"]["kind"] == "awaiting_input"
        assert _chat()["context"]["mode"] == "general"


async def test_pending_permission_represents_on_load(fake_backend, make_app):
    """A pending permission interrupt is re-presented inline on load."""
    fake_backend.chat_context = {
        "context": {"mode": "general"},
        "pending_interrupt": {
            "kind": "permission",
            "requests": [
                {
                    "kind": "outside",
                    "directory": "/tmp/x",
                    "tool": "read_file",
                    "confidence": "high",
                }
            ],
            "interrupt_id": "p9",
        },
    }
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.screen.query_one(PermissionPanel)
        assert app.screen.query_one("#query-input-frame").display is False


async def test_retry_resumes_hydrated_unanswered_chat(fake_backend, make_app):
    """A hydrated chat with an unanswered user turn offers Retry (resume)."""
    fake_backend.messages["test-chat"] = [
        {"role": "user", "content": "failed run", "created_at": 1700000000.0},
    ]
    fake_backend.scripts = [
        [{"type": "complete", "message_for_user": "recovered"}],
    ]

    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._retryable is True

        app.action_retry()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

    assert fake_backend.calls
    assert fake_backend.calls[-1]["resume"] is True


async def test_retry_disabled_for_hydrated_completed_chat(fake_backend, make_app):
    """A hydrated chat ending in an assistant reply does not offer Retry."""
    fake_backend.messages["test-chat"] = [
        {"role": "user", "content": "hello", "created_at": 1700000000.0},
        {"role": "assistant", "content": "done", "created_at": 1700000000.0},
    ]

    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app._retryable is False

        calls_before = len(fake_backend.calls)
        app.action_retry()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert len(fake_backend.calls) == calls_before


async def test_input_ask_mounts_inline_panel(fake_backend, make_app):
    """An input ask mounts the inline panel and answers positionally."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "input",
                    "questions": [{"step_number": 1, "question": "Which file?"}],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        app.screen.query_one("#hitl-answer-0", Input).value = "a.txt"
        app.screen.query_one("#hitl-answer", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {"answers": ["a.txt"]}


async def test_guidance_input_ask_renders_plan_history_sections(fake_backend, make_app):
    """A budget-exhausted guidance ask mounts the abandoned plan sections."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "input",
                    "sections": [
                        {
                            "title": "Plan version 1 (abandoned)",
                            "body": "Abandoned: tool failed\nSteps:\n[FAILED] 1. read",
                        }
                    ],
                    "questions": [
                        {
                            "step_number": 2,
                            "summary": "Provide guidance to continue",
                            "question": (
                                "The automated replan budget is exhausted. "
                                "How should I proceed?"
                            ),
                        }
                    ],
                    "interrupt_id": "i1",
                },
            }
        ],
    ]

    app = make_app(fake_backend)
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        title = app.screen.query_one("#hitl-section-0-title", Static)
        assert str(title.render()) == "Plan version 1 (abandoned)"
        body = app.screen.query_one("#hitl-section-0-body", Static)
        assert "Abandoned: tool failed" in str(body.render())
        assert app.screen.query_one("#hitl-answer-0", Input)


async def test_plain_input_ask_renders_questions_without_plan_history(
    fake_backend, make_app
):
    """A plain input ask shows its questions without abandoned plan versions."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "input",
                    "questions": [
                        {"step_number": 2, "question": "How should I proceed?"}
                    ],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        assert len(app.screen.query("#hitl-section-0-title")) == 0
        assert len(app.screen.query("#hitl-section-0-body")) == 0
        assert app.screen.query_one("#hitl-answer-0", Input)
        app.screen.query_one("#hitl-answer-0", Input).value = "try again"
        app.screen.query_one("#hitl-answer", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {"answers": ["try again"]}


async def test_input_ask_separates_multiple_questions(fake_backend, make_app):
    """A multi-question input ask puts one divider between consecutive questions."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "input",
                    "questions": [
                        {"step_number": 1, "question": "Which file?"},
                        {"step_number": 2, "question": "How should I proceed?"},
                    ],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        panel = app.screen.query_one(HitlPanel)
        assert len(panel.query("Rule.hitl-question-divider")) == 1
        assert len(panel.query("#hitl-answer-0")) == 1
        assert len(panel.query("#hitl-answer-1")) == 1
        # Each answer field rides in the scrolling payload directly beneath its
        # own question, in question order; the footer holds only the buttons.
        payload = panel.query_one(".hitl-text")
        widgets = list(payload.children)
        questions = ["Which file?", "How should I proceed?"]
        for index, question in enumerate(questions):
            field = payload.query_one(f"#hitl-answer-{index}", Input)
            position = widgets.index(field)
            above = widgets[position - 1]
            # Only a question after the first is preceded by a divider.
            if above.has_class("hitl-question-divider"):
                above = widgets[position - 2]
            assert isinstance(above, Static)
            assert str(above.render()) == question
        assert [field.id for field in payload.query(Input)] == [
            "hitl-answer-0",
            "hitl-answer-1",
        ]
        footer = panel.query_one(".hitl-footer")
        assert len(footer.query(Input)) == 0
        assert footer.query_one("#hitl-answer", Button)
        assert footer.query_one("#hitl-cancel", Button)
        app.screen.query_one("#hitl-answer-0", Input).value = "a.txt"
        app.screen.query_one("#hitl-answer-1", Input).value = "try again"
        app.screen.query_one("#hitl-answer", Button).press()
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["interrupt_response"] == {
        "answers": ["a.txt", "try again"]
    }


async def test_inline_panel_swaps_the_composer(fake_backend, make_app):
    """The ask replaces the composer while active and restores it on a decision."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {"kind": "review", "headline": "Approve", "interrupt_id": "i1"},
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one("#query-input-frame").display is False
        hints = str(app.screen.query_one("#key-hints", Static).render())
        # The ask's key hints match the panel's current controls.
        assert "Continue" in hints
        assert "Revise with feedback" in hints
        assert "Cancel (Esc)" in hints
        # The retired review wording is gone.
        assert "Approve" not in hints
        assert "Request changes" not in hints
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)
        assert app.screen.query_one("#query-input-frame").display is True
        assert "Enter send" in str(app.screen.query_one("#key-hints", Static).render())


async def test_query_textarea_enter_is_inert_when_submit_on_enter_is_false() -> None:
    """Enter posts no Submitted when ``submit_on_enter`` is disabled."""
    from klea_utils.ui.tui.components.input import QueryTextArea
    from textual.app import App, ComposeResult
    from textual.message import Message

    posted: list[Message] = []

    class _Probe(QueryTextArea):
        def post_message(self, message: Message) -> bool:
            posted.append(message)
            return super().post_message(message)

    class _Harness(App):
        def compose(self) -> ComposeResult:
            yield _Probe(id="query-input", submit_on_enter=False)

    async with _Harness().run_test() as pilot:
        field = pilot.app.query_one("#query-input", QueryTextArea)
        field.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert not any(
            isinstance(message, QueryTextArea.Submitted) for message in posted
        )


async def test_query_textarea_enter_submits_by_default() -> None:
    """The default ``submit_on_enter`` still posts Submitted on Enter."""
    from klea_utils.ui.tui.components.input import QueryTextArea
    from textual.app import App, ComposeResult
    from textual.message import Message

    posted: list[Message] = []

    class _Probe(QueryTextArea):
        def post_message(self, message: Message) -> bool:
            posted.append(message)
            return super().post_message(message)

    class _Harness(App):
        def compose(self) -> ComposeResult:
            yield _Probe(id="query-input")

    async with _Harness().run_test() as pilot:
        field = pilot.app.query_one("#query-input", QueryTextArea)
        field.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()
        assert any(isinstance(message, QueryTextArea.Submitted) for message in posted)


async def test_inline_panel_keeps_the_transcript_scrollable(fake_backend, make_app):
    """The transcript stays mounted and scrollable while a panel is active."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {"kind": "review", "headline": "Approve", "interrupt_id": "i1"},
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        assert app.screen.query_one(HitlPanel)
        transcript = app.screen.query_one("#transcript", Transcript)
        assert transcript.display is True
        for index in range(40):
            await transcript.append(
                {
                    "text": f"line {index}",
                    "stamp": "",
                    "role": "assistant",
                    "header": "",
                }
            )
        await pilot.pause()
        assert transcript.max_scroll_y > 0
        transcript.scroll_home(animate=False)
        await pilot.pause()
        assert transcript.scroll_y == 0
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)


async def test_hydration_rebuilds_panes_and_token_usage(fake_backend, make_app):
    """Stored events + the usage projection hydrate the panes on load."""
    fake_backend.chat_events = [
        {"type": "query", "text": "hello", "stamp": "10:00:00"},
        {
            "type": "inspect",
            "node": "Plan",
            "data": {"heading": "Plan", "summary": "1 step", "details": {}},
        },
        {
            "type": "state",
            "node": "Plan",
            "data": {"key": "plan", "heading": "Plan", "display": "[x] Step 1"},
        },
    ]
    fake_backend.chat_context = {
        "context": None,
        "pending_interrupt": None,
        "usage": {
            "input_tokens": 5,
            "output_tokens": 3,
            "total_tokens": 8,
            "cached_tokens": 2,
        },
    }
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        chat = _chat()
        assert [e["type"] for e in chat["inspector_entries"]] == ["query", "inspect"]
        assert chat["state_sections"]["plan"]["display"] == "[x] Step 1"
        assert chat["token_usage"]["total_tokens"] == 8
        assert chat["token_usage"]["cached_tokens"] == 2


async def test_active_chat_is_keyed_by_user(fake_backend, make_app):
    """The keyed store entry is ``{user_id}:{chat_id}`` for the active chat."""
    app = make_app(user_id="u1", chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    assert "u1:c1" in chats


async def test_resume_specific_chat(fake_backend, make_app):
    """--resume loads the given chat and renders its messages."""
    fake_backend.messages["c9"] = [
        {"role": "user", "content": "old q", "created_at": 0},
        {"role": "assistant", "content": "old a", "created_at": 0},
    ]
    app = make_app(resume_chat_id="c9")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.ctx.chat_id == "c9"
        chat = chats[":c9"]
        assert [message["text"] for message in chat["messages"]] == ["old q", "old a"]
        transcript = app.screen.query_one("#transcript")
        assert len(list(transcript.children)) == 2


async def test_multi_section_ask_renders_titles_verbatim(fake_backend, make_app):
    """Each payload title appears once, in order, as a plan entry header."""
    fake_backend.scripts = [
        [
            {
                "type": "interrupt",
                "data": {
                    "kind": "review",
                    "headline": "Review these plans",
                    "sections": [
                        {"title": "Plan A", "body": "alpha"},
                        {"title": "Plan B", "body": "beta"},
                        {"title": "   ", "body": "gamma"},
                    ],
                    "interrupt_id": "i1",
                },
            }
        ],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        plans = [
            message for message in _chat()["messages"] if message["role"] == "plan"
        ]
        # The empty title falls back to "Details"; titles are never given a
        # synthetic "Option N" label and appear once each, in payload order.
        assert [message["header"] for message in plans] == [
            "",
            "Plan A",
            "Plan B",
            "Details",
        ]
        assert not any("Option" in message["header"] for message in plans)
        assert "Review these plans" in plans[0]["text"]
        assert "alpha" in plans[1]["text"]
        assert "beta" in plans[2]["text"]
        assert "gamma" in plans[3]["text"]
        panel = app.screen.query_one(HitlPanel)
        assert not panel.query(".hitl-section-title")
        assert not panel.query(Collapsible)
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)


async def test_continue_picks_most_recent(fake_backend, make_app):
    """--continue activates the most recently updated chat."""
    fake_backend.chats = [{"chat_id": "c2"}, {"chat_id": "c1"}]
    app = make_app(continue_session=True)
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.ctx.chat_id == "c2"


async def test_switch_blocked_while_streaming(fake_backend, make_app, monkeypatch):
    """load_chat is refused while a run is streaming (I2)."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()  # never completes until cancelled

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await app.load_chat("c2")
        assert app.ctx.chat_id == "c1"
        assert app._worker is not None
        app._worker.cancel()
        await pilot.pause()


async def test_session_picker_switches(fake_backend, make_app):
    """Ctrl+S opens the picker; choosing a chat switches to it."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B"},
        {"chat_id": "c1", "title": "A"},
    ]
    fake_backend.messages["c2"] = [{"role": "user", "content": "hi2", "created_at": 0}]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        list_view = app.screen.query_one("#sessions-list", ListView)
        list_view.index = 0
        list_view.action_select_cursor()
        await _settle(pilot, app)

    assert app.ctx.chat_id == "c2"
    assert [m["text"] for m in chats[":c2"]["messages"]] == ["hi2"]


async def test_session_picker_shows_first_query_preview(fake_backend, make_app):
    """The highlighted session's preview renders below the action buttons."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B", "preview": "show me the models"},
        {"chat_id": "c1", "title": "A"},
    ]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        list_view = app.screen.query_one("#sessions-list", ListView)
        preview = app.screen.query_one("#sessions-preview", Static)
        assert (
            "show me the models"
            not in list_view.children[0].query_one(Label).render().plain
        )
        assert "show me the models" in str(preview.render())

        # Highlighting a session without a preview clears the hint.
        list_view.index = 1
        await pilot.pause()
        assert str(preview.render()) == ""


async def test_session_picker_rename(fake_backend, make_app):
    """Renaming from the picker calls the server and updates the local name."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B"},
        {"chat_id": "c1", "title": "A"},
    ]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        app.screen.query_one("#sessions-rename", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, SessionRename)
        app.screen.query_one("#rename-input", Input).value = "Renamed B"
        app.screen.query_one("#rename-save", Button).press()
        await _settle(pilot, app)

    assert fake_backend.renames == [{"chat_id": "c2", "title": "Renamed B"}]
    assert chats[":c2"]["name"] == "Renamed B"


async def test_session_picker_delete_inactive(fake_backend, make_app):
    """Deleting a non-active chat removes it without switching."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B"},
        {"chat_id": "c1", "title": "A"},
    ]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        app.screen.query_one("#sessions-delete", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, SessionDelete)
        app.screen.query_one("#delete-confirm", Button).press()
        await _settle(pilot, app)

    assert fake_backend.deletes == ["c2"]
    assert ":c2" not in chats
    assert app.ctx.chat_id == "c1"


async def test_session_delete_cancelled_keeps_chat(fake_backend, make_app):
    """Cancelling the delete confirmation keeps the session."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B"},
        {"chat_id": "c1", "title": "A"},
    ]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        app.screen.query_one("#sessions-delete", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, SessionDelete)
        app.screen.query_one("#delete-cancel", Button).press()
        await pilot.pause()
        # Cancelling returns to the picker; nothing was deleted.
        assert isinstance(app.screen, SessionPicker)

    assert fake_backend.deletes == []
    assert app.ctx.chat_id == "c1"


async def test_session_delete_active_switches(fake_backend, make_app):
    """Deleting the active chat switches to the most recent remaining chat."""
    fake_backend.chats = [
        {"chat_id": "c2", "title": "B"},
        {"chat_id": "c1", "title": "A"},
    ]
    fake_backend.messages["c1"] = [{"role": "user", "content": "hi1", "created_at": 0}]
    app = make_app(chat_id="c2")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen, SessionPicker)
        app.screen.query_one("#sessions-delete", Button).press()
        await pilot.pause()
        assert isinstance(app.screen, SessionDelete)
        app.screen.query_one("#delete-confirm", Button).press()
        await _settle(pilot, app)

    assert fake_backend.deletes == ["c2"]
    assert app.ctx.chat_id == "c1"
    assert [m["text"] for m in chats[":c1"]["messages"]] == ["hi1"]


async def test_open_sessions_blocked_while_streaming(
    fake_backend, make_app, monkeypatch
):
    """Ctrl+S is refused while a run is streaming (I2)."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert not isinstance(app.screen, SessionPicker)
        assert app._worker is not None
        app._worker.cancel()
        await pilot.pause()


async def test_exit_command_quits(fake_backend, make_app, monkeypatch):
    """A client ``/exit`` quits the application."""
    exited: list[bool] = []
    app = make_app(chat_id="c1")
    monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        await _submit(pilot, app, "/exit")
        await _settle(pilot, app)
    assert exited == [True]


async def test_ctrl_q_confirms_before_quitting(fake_backend, make_app, monkeypatch):
    """Ctrl+Q opens the exit confirmation; confirming quits."""
    exited: list[bool] = []
    app = make_app(chat_id="c1")
    monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert isinstance(app.screen, ExitConfirm)
        assert exited == []  # not until confirmed
        app.screen.query_one("#exit-confirm", Button).press()
        await _settle(pilot, app)
    assert exited == [True]


async def test_ctrl_q_cancel_does_not_quit(fake_backend, make_app, monkeypatch):
    """Cancelling the exit confirmation keeps the app running."""
    exited: list[bool] = []
    app = make_app(chat_id="c1")
    monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert isinstance(app.screen, ExitConfirm)
        app.screen.query_one("#exit-cancel", Button).press()
        await pilot.pause()
    assert exited == []


async def test_exit_command_stops_run_then_quits(fake_backend, make_app, monkeypatch):
    """``/exit`` while streaming stops the run, then quits."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    cancelled: list[str] = []

    async def _fake_cancel(server_url, chat_id, user_id=""):
        cancelled.append(chat_id)

    monkeypatch.setattr("klea_utils.api.sse.request_cancel", _fake_cancel)

    exited: list[bool] = []
    app = make_app(chat_id="c1")
    monkeypatch.setattr(app, "exit", lambda *a, **k: exited.append(True))
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        assert app._streaming
        await _submit(pilot, app, "/exit")
        await _settle(pilot, app)
    assert cancelled == ["c1"]
    assert exited == [True]


async def test_toggle_inspector_view(fake_backend, make_app):
    """Ctrl+T toggles the inspector view."""
    fake_backend.scripts = [
        [
            {
                "type": "inspect",
                "node": "N",
                "data": {"heading": "N", "summary": "s", "details": {"x": 1}},
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        app.screen.query_one("#query-input", TextArea).focus()
        await pilot.press("ctrl+t")
        await pilot.pause()
        inspector = app.screen.query_one("#inspector")
        assert inspector.display is True
        assert list(inspector.query(Collapsible))
        # Toggling back returns to the transcript.
        await pilot.press("ctrl+t")
        await pilot.pause()
        assert inspector.display is False


async def test_ctrl_t_toggles_view_from_anywhere(fake_backend, make_app):
    """Ctrl+T toggles the view even when the query input is not focused."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        app.screen.query_one("#query-input", TextArea).blur()
        await pilot.pause()
        await pilot.press("ctrl+t")
        await pilot.pause()
        assert app.screen.query_one("#inspector").display is True


async def test_status_panel_shows_state_and_usage(fake_backend, make_app):
    """The status panel renders state sections and token usage."""
    fake_backend.scripts = [
        [
            {"type": "context", "data": {"mode": "general"}},
            {
                "type": "state",
                "node": "Planner",
                "data": {"heading": "Plan", "display": "step 1"},
            },
            {
                "type": "usage",
                "node": "n",
                "data": {
                    "details": {
                        "input_tokens": 3,
                        "output_tokens": 1,
                        "cached_tokens": 2,
                    }
                },
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        panel = app.screen.query_one("#status")
        titles = [str(collapsible.title) for collapsible in panel.query(Collapsible)]
        statics = [str(static.render()) for static in panel.query(Static)]
        assert "Plan" in titles
        assert "context" not in titles
        assert any("3 in/1 out/2 cached" in text for text in statics)


async def test_status_panel_shows_per_model_usage(fake_backend, make_app):
    """The usage group heads with the thread total and lists each model."""
    from klea_utils.ui.state import (
        format_token_usage,
        format_token_usage_compact,
        format_token_usage_lines,
    )

    totals = {"input_tokens": 10, "output_tokens": 4, "cached_tokens": 2}
    by_model = {
        "anthropic:model-a": {
            "input_tokens": 6,
            "output_tokens": 3,
            "cached_tokens": 1,
        },
        "openai:model-b": {
            "input_tokens": 4,
            "output_tokens": 1,
            "cached_tokens": 1,
        },
    }
    # The breakdown is hydration-sourced (the live usage event has no model
    # identity), so it arrives through the context body.
    fake_backend.chat_context = {"usage": totals, "usage_by_model": by_model}
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot, app)
        usage = app.screen.query_one("#status-usage", Collapsible)
        # The total line is the heading and the group starts collapsed.
        assert usage.collapsed is True
        assert str(usage.title) == format_token_usage_compact(totals)
        assert str(usage.title) == "10 in/4 out/2 cached"
        # Expanding reveals one provider heading per provider, with each
        # model and its usage row indented beneath it.
        usage.collapsed = False
        await pilot.pause()
        from klea_utils.ui.tui.components.status_panel import _section_id

        for model, model_usage in by_model.items():
            provider, _, model_name = model.partition(":")
            heading = usage.query_one(
                f"#{_section_id(f'usage-provider-{provider}')}", SelectableStatic
            )
            assert str(heading.render()) == f"- {provider}"
            model_widget = usage.query_one(
                f"#{_section_id(f'usage-{provider}-{model_name}')}", SelectableStatic
            )
            assert str(model_widget.render()) == f"  {model_name}"
            # The single verbose line is split into separate input and output
            # lines, each one indent level deeper than the model label and
            # together matching the shared verbose format.
            in_line, out_line = format_token_usage_lines(model_usage)
            assert f"{in_line} / {out_line}" == format_token_usage(model_usage)
            effort_widget = usage.query_one(
                f"#{_section_id(f'usage-{provider}-{model_name}-default')}",
                SelectableStatic,
            )
            assert "(default)" in str(effort_widget.render())
            in_widget = usage.query_one(
                f"#{_section_id(f'usage-in-{provider}-{model_name}-default')}",
                SelectableStatic,
            )
            assert in_line in str(in_widget.render())
            out_widget = usage.query_one(
                f"#{_section_id(f'usage-out-{provider}-{model_name}-default')}",
                SelectableStatic,
            )
            assert out_line in str(out_widget.render())


async def test_status_panel_divider_closes_the_static_usage_area(
    fake_backend, make_app
):
    """The divider ends the static usage area and is not part of the plan scroll."""
    from klea_utils.ui.tui.components.status_panel import _section_id

    totals = {"input_tokens": 10, "output_tokens": 4, "cached_tokens": 2}
    by_model = {
        "anthropic:model-a": {
            "input_tokens": 10,
            "output_tokens": 4,
            "cached_tokens": 2,
        }
    }
    fake_backend.chat_context = {"usage": totals, "usage_by_model": by_model}
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot, app)
        # A plan section pins what the scrolling region holds: it must start
        # directly with the section, never with a separator.
        chat = _chat()
        chat["model_info"] = {
            "chat": {"model": "openai:gpt-4o", "required": True, "credential": {}},
            "plan": {"model": "openai:gpt-4o", "required": True, "credential": {}},
        }
        chat["state_sections"]["plan"] = {
            "heading": "Plan",
            "display": "step 1",
            "summary": "",
            "details": {},
            "preformatted": False,
        }
        await app.screen.refresh_status(chat)
        await pilot.pause()

        usage = app.screen.query_one("#status-usage", Collapsible)
        usage.collapsed = False
        await pilot.pause()

        fixed = app.screen.query_one("#status-fixed", Vertical)
        scroll = app.screen.query_one("#status-scroll", VerticalScroll)

        dividers = list(app.screen.query(".status-divider"))
        assert len(dividers) == 1
        divider = dividers[0]
        # The divider belongs to the static usage block: it is that block's
        # last child, so it closes the usage rows and never scrolls.
        assert divider.parent is fixed
        assert list(fixed.children)[-1] is divider
        assert usage.parent is fixed

        # The scrolling region starts directly with the plan: no leading
        # separator is mounted above it.
        assert list(scroll.query(".status-divider")) == []
        assert next(iter(scroll.children)).id == _section_id("plan")

        # No blank text element is left after the last usage row.
        last_usage = usage.query_one(
            f"#{_section_id('usage-out-anthropic-model-a-default')}", SelectableStatic
        )
        usage_widgets = list(usage.query(SelectableStatic))
        assert usage_widgets[-1] is last_usage
        assert str(last_usage.render()).strip()
        assert all(str(widget.render()).strip() for widget in usage_widgets)

        # The Models group abuts the usage group: no separator sits between
        # the two expansions, so the usage rows follow the model list directly.
        children = list(fixed.children)
        models = list(app.screen.query("#status-models"))
        if models:
            models_group = models[0]
            assert models_group.parent is fixed
            assert usage.parent is fixed
            # Identity/order: in the fixed block the usage group is the very
            # next sibling after the models group.  Any rule, border or spacer
            # inserted between them would break this identity check.
            models_index = children.index(models_group)
            assert children[models_index + 1] is usage
            # No blank-row gap: the usage group starts exactly where the
            # models group ends, so a spacer reintroduced via margin/padding
            # cannot slip in between the two groups.
            assert usage.region.y == models_group.region.y + models_group.region.height
        # A border is drawn on top of the group box, so the region checks
        # above cannot see it: assert the computed top border directly.
        # Textual 8.2.8's Collapsible default is ``border-top: hkey
        # $background``, which is what drew the line at the models/usage
        # boundary; ``border-top: none`` normalises to the empty border type
        # (``''``, not the string ``"none"``), so either group bringing the
        # default keyline back fails here.
        assert usage.styles.border_top[0] == ""
        if models:
            assert models_group.styles.border_top[0] == ""
        # The single end-of-usage divider remains the last child and is the
        # only divider in the fixed block.
        assert children[-1] is divider
        assert list(fixed.query(".status-divider")) == [divider]


async def test_status_panel_single_separator_above_first_section(
    fake_backend, make_app
):
    """N state sections draw N-1 separators: the first section has no keyline."""
    from klea_utils.ui.tui.components.status_panel import _section_id

    # The fixed block must carry content: the closing rule is only mounted
    # when it does, and the duplicate separator needs that rule present.
    totals = {"input_tokens": 10, "output_tokens": 4, "cached_tokens": 2}
    by_model = {
        "anthropic:model-a": {
            "input_tokens": 10,
            "output_tokens": 4,
            "cached_tokens": 2,
        }
    }
    fake_backend.chat_context = {"usage": totals, "usage_by_model": by_model}
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot, app)
        chat = _chat()
        chat["model_info"] = {
            "chat": {"model": "openai:gpt-4o", "required": True, "credential": {}},
            "plan": {"model": "openai:gpt-4o", "required": True, "credential": {}},
        }
        chat["state_sections"] = {
            "plan": {
                "heading": "Plan",
                "display": "step 1",
                "summary": "",
                "details": {},
                "preformatted": False,
            },
            "tasks": {
                "heading": "Tasks",
                "display": "task 1",
                "summary": "",
                "details": {},
                "preformatted": False,
            },
        }
        await app.screen.refresh_status(chat)
        await pilot.pause()

        fixed = app.screen.query_one("#status-fixed", Vertical)
        scroll = app.screen.query_one("#status-scroll", VerticalScroll)

        # The static block still ends with exactly one closing rule.
        assert len(list(fixed.query(".status-divider"))) == 1

        # The scrolling region starts directly with the first section and
        # carries no separator of its own.
        assert list(scroll.query(".status-divider")) == []
        first_section = next(iter(scroll.children))
        assert first_section.id == _section_id("plan")
        # The first section's top keyline is suppressed, so the closing rule
        # above the scrolling region is not doubled.
        assert first_section.styles.border_top[0] == ""

        # A later section still draws its keyline: N sections, N-1 separators.
        later_section = scroll.query_one(f"#{_section_id('tasks')}")
        assert later_section is not first_section
        assert later_section.styles.border_top[0] != ""


async def test_app_chrome_and_dialog_text_is_selectable(fake_backend, make_app):
    """App chrome and dialog text use the shared selectable widget."""
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _settle(pilot, app)
        for selector in ("#view-toggle", "#key-hints", "#chat-title", "#chat-name"):
            assert isinstance(app.screen.query_one(selector), SelectableStatic)
        hints = str(app.screen.query_one("#key-hints", SelectableStatic).render())
        assert "Ctrl+C copy" in hints
        assert "Ctrl+G stop" in hints

        app.screen.query_one("#query-input", TextArea).blur()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert isinstance(app.screen.query_one("#sessions-title"), SelectableStatic)
        assert isinstance(app.screen.query_one("#sessions-preview"), SelectableStatic)
        await pilot.press("escape")
        await pilot.pause()


async def test_status_and_inspector_text_is_selectable(fake_backend, make_app):
    """Status and inspector text use the shared selectable widget."""
    fake_backend.scripts = [
        [
            {
                "type": "state",
                "node": "Planner",
                "data": {"heading": "Plan", "display": "**step 1**"},
            },
            {
                "type": "inspect",
                "node": "Planner",
                "data": {
                    "heading": "Planner",
                    "summary": "inspect summary",
                    "details": {},
                },
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

        panel = app.screen.query_one("#status")
        status_texts = []
        for widget in panel.query(SelectableStatic):
            result = widget.get_selection(Selection(None, None))
            if result is not None:
                status_texts.append(result[0])
        assert any("step 1" in text for text in status_texts)

        await app.screen.toggle_view()
        await pilot.pause()
        inspector = app.screen.query_one("#inspector")
        for collapsible in inspector.query(Collapsible):
            collapsible.collapsed = False
        await pilot.pause()
        inspector_texts = []
        for widget in inspector.query(SelectableStatic):
            result = widget.get_selection(Selection(None, None))
            if result is not None:
                inspector_texts.append(result[0])
        assert any("inspect summary" in text for text in inspector_texts)


async def test_status_panel_scrolls_when_content_overflows(fake_backend, make_app):
    """The status panel scrolls (and auto-scrolls to the end) on overflow."""
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await _settle(pilot, app)
        chat = _chat()
        chat["state_sections"] = {
            f"k{i}": {
                "heading": f"Section {i}",
                "display": "\n".join(f"line {j}" for j in range(4)),
            }
            for i in range(10)
        }
        await app.screen.refresh_status(chat)
        # Only the state-section body scrolls; the top (extras/models/usage) is
        # fixed.
        scroll = app.screen.query_one("#status-scroll", VerticalScroll)

        # scroll_end runs after the next refresh, which can take a few frames
        # on a slow runner.
        async def _wait_for_tail() -> None:
            for _ in range(20):
                await pilot.pause()
                if scroll.max_scroll_y > 0 and scroll.scroll_y == scroll.max_scroll_y:
                    break

        await _wait_for_tail()
        assert scroll.max_scroll_y > 0
        assert scroll.scroll_y == scroll.max_scroll_y
        extras = app.screen.query_one("#status-extras")
        assert extras.region.y < scroll.region.y  # fixed above the scroll body

        # A refresh keeps the current offset when the pane is not at the bottom.
        scroll.scroll_home(animate=False)
        await pilot.pause()
        await app.screen.refresh_status(chat)
        await pilot.pause()
        assert scroll.max_scroll_y > 0
        assert scroll.scroll_y == 0

        # Once the pane is back at the bottom, a refresh follows the tail again.
        scroll.scroll_end(animate=False)
        await pilot.pause()
        await app.screen.refresh_status(chat)
        await _wait_for_tail()
        assert scroll.scroll_y == scroll.max_scroll_y


async def test_status_panel_shows_models(fake_backend, make_app):
    """The status panel lists the selected models and flags a missing one."""
    fake_backend.model_info = {
        "chat": {"model": "openai:gpt-4o", "required": True, "credential": {}},
        "plan": {"model": "", "required": True, "credential": {}},
    }
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        panel = app.screen.query_one("#status")
        texts = [str(static.render()) for static in panel.query(Static)]
        assert any("gpt-4o" in text for text in texts)
        assert any("Not set" in text for text in texts)
        # Each role shows its provider, with the model indented beneath.
        assert "- Chat: openai" in texts
        assert any(text.strip() == "gpt-4o" for text in texts)
        assert any("Select a model to start" in text for text in texts)


async def test_models_group_is_a_persistent_collapsible(fake_backend, make_app):
    """The models group is collapsed by default and keeps its state on refresh."""
    fake_backend.model_info = {
        "chat": {"model": "openai:gpt-4o", "required": True, "credential": {}}
    }
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        models = app.screen.query_one("#status-models", Collapsible)
        assert models.collapsed is True
        models.collapsed = False
        await pilot.pause()
        assert _chat().get("status_models_expanded") is True
        # A status refresh rebuilds the group but keeps it expanded.
        await app.screen.refresh_status(_chat())
        await pilot.pause()
        assert app.screen.query_one("#status-models", Collapsible).collapsed is False


async def test_status_panel_shows_chat_name(fake_backend, make_app):
    """The status panel header shows the chat name and id."""
    app = make_app(chat_id="calm-river")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        text = str(app.screen.query_one("#chat-name", Static).render())
        assert "calm-river" in text
        assert "Calm River" not in text
        assert "calm-river" in text


async def test_long_message_collapses_and_expands(fake_backend, make_app):
    """A long message is clipped to a few lines and can be expanded."""
    long_text = "\n\n".join(f"paragraph {i}" for i in range(20))
    fake_backend.scripts = [[{"type": "complete", "message_for_user": long_text}]]
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        scroll = block.query_one(".message-scroll", VerticalScroll)
        assert scroll.virtual_size.height > block.COLLAPSED_LINES
        # Clipped to the collapsed height.
        assert scroll.size.height == block.COLLAPSED_LINES
        block.action_toggle_expand()
        await pilot.pause()
        # Expanded shows the full text.
        assert scroll.size.height > block.COLLAPSED_LINES


async def test_message_text_can_be_selected_and_copied(
    fake_backend, make_app, monkeypatch
):
    """A drag selects message text and Ctrl+C copies it."""
    copied: list[str] = []
    monkeypatch.setattr(
        "klea_utils.ui.tui.app.copy_to_system_clipboard",
        lambda text: copied.append(text) or True,
    )
    fake_backend.scripts = [
        [{"type": "complete", "message_for_user": "Alpha beta gamma"}]
    ]
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        scroll = block.query_one(".message-scroll", VerticalScroll)
        body = scroll.query_one(SelectableStatic)
        await pilot.mouse_down(body, offset=(0, 0))
        await pilot.mouse_up(body, offset=(5, 0))
        await pilot.pause()

        selected = app.screen.get_selected_text()
        assert selected is not None
        assert "Alpha" in selected

        await pilot.press("ctrl+c")
        await pilot.pause()
        assert "Alpha" in app.clipboard
        assert copied
        assert "Alpha" in copied[0]


async def test_drag_selection_does_not_toggle_message_expansion(fake_backend, make_app):
    """A drag selects text without expanding the bubble; a click still expands."""
    long_text = "\n\n".join(f"paragraph {i}" for i in range(20))
    fake_backend.scripts = [[{"type": "complete", "message_for_user": long_text}]]
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        scroll = block.query_one(".message-scroll", VerticalScroll)
        body = scroll.query_one(SelectableStatic)
        assert not scroll.has_class("-expanded")

        await pilot.mouse_down(body, offset=(0, 0))
        await pilot.mouse_up(body, offset=(5, 1))
        await pilot.pause()
        assert not scroll.has_class("-expanded")
        assert app.screen.selections

        app.screen.clear_selection()
        await pilot.click(body)
        await pilot.pause()
        assert scroll.has_class("-expanded")


async def test_long_message_hint_mentions_drag_to_select(fake_backend, make_app):
    """The overflow hint explains both expansion and drag selection."""
    long_text = "\n\n".join(f"paragraph {i}" for i in range(20))
    fake_backend.scripts = [[{"type": "complete", "message_for_user": long_text}]]
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        hint = block.query_one(".message-more", Static)
        assert "drag to select" in str(hint.render())


async def test_expanded_message_body_does_not_scroll(fake_backend, make_app):
    """An expanded long message scrolls with the transcript, not on its own."""
    long_text = "\n\n".join(f"para {i}" for i in range(60))
    fake_backend.scripts = [[{"type": "complete", "message_for_user": long_text}]]
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        block.action_toggle_expand()
        await pilot.pause()
        scroll = block.query_one(".message-scroll", VerticalScroll)
        # Only the transcript scrolls when a message is expanded.
        assert scroll.styles.overflow_y == "hidden"
        assert not scroll.show_vertical_scrollbar


async def test_message_blocks_have_padding(fake_backend, make_app):
    """Transcript message blocks have vertical padding so they read as blocks."""
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).first()
        assert block.styles.padding.top >= 1
        assert block.styles.padding.bottom >= 1


async def test_message_block_renders_right_aligned_timestamp(fake_backend, make_app):
    """The stamp shares one footer row with the hint, right-aligned."""
    long_text = "\n\n".join(f"paragraph {i}" for i in range(20))
    fake_backend.scripts = [[{"type": "complete", "message_for_user": long_text}]]
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        stamp = block.query_one(".message-stamp", Static)
        assert str(stamp.render())
        assert stamp.styles.text_align == "right"
        # The hint and the stamp share one footer row, hint first.
        hint = block.query_one(".message-more", Static)
        assert hint.region.y == stamp.region.y
        assert hint.region.x < stamp.region.x
        assert "drag to select" in str(hint.render())


async def test_short_message_is_not_collapsed(fake_backend, make_app):
    """A short message gets no clip and no expand hint."""
    app = make_app()
    async with app.run_test(size=(80, 30)) as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        block = app.screen.query(MessageBlock).last()
        scroll = block.query_one(".message-scroll", VerticalScroll)
        assert scroll.virtual_size.height <= block.COLLAPSED_LINES
        assert not block.can_focus


async def test_status_details_with_brackets_render(fake_backend, make_app):
    """JSON details with ``[]``/``=`` do not crash Rich markup parsing."""
    fake_backend.scripts = [
        [
            {
                "type": "state",
                "node": "Planner",
                "data": {
                    "heading": "Plan",
                    "details": {
                        "steps": "[StepOutput(step='pwd', kind='tool', "
                        "suggested_tools=['run_command'], depends_on=[])]"
                    },
                },
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        panel = app.screen.query_one("#status")
        assert list(panel.query(Collapsible))


async def test_inspector_keeps_offset_and_follows_tail(fake_backend, make_app):
    """A scrolled-up inspector keeps its offset; the bottom follows the tail."""
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        screen = app._screen
        assert screen is not None
        await screen.show_view("inspector")
        entries: list[dict] = [
            {"type": "query", "text": "overflow", "stamp": "10:00:00"}
        ]
        for index in range(80):
            entries.append(
                {
                    "type": "inspect",
                    "node": "N",
                    "heading": f"Entry {index}",
                    "summary": "s",
                    "details": {},
                }
            )
        await screen.refresh_inspector(entries)
        await pilot.pause()
        inspector = screen.query_one("#inspector")
        assert inspector.max_scroll_y > 0
        # A user who scrolled up keeps their offset across an update.
        inspector.scroll_to(y=5, animate=False)
        await pilot.pause()
        for index in range(5):
            entries.append(
                {
                    "type": "inspect",
                    "node": "N",
                    "heading": f"Late {index}",
                    "summary": "s",
                    "details": {},
                }
            )
        await screen.refresh_inspector(entries)
        await pilot.pause()
        assert abs(inspector.scroll_y - 5) <= 1
        # Back at the bottom: the update follows the newest entry.
        inspector.scroll_end(animate=False)
        await pilot.pause()
        for index in range(5):
            entries.append(
                {
                    "type": "inspect",
                    "node": "N",
                    "heading": f"Tail {index}",
                    "summary": "s",
                    "details": {},
                }
            )
        await screen.refresh_inspector(entries)
        await pilot.pause()
        assert inspector.scroll_y >= inspector.max_scroll_y - 1


async def test_inspector_details_with_brackets_render(fake_backend, make_app):
    """An expanded inspector entry with bracketed details does not crash."""
    fake_backend.scripts = [
        [
            {
                "type": "inspect",
                "node": "N",
                "data": {
                    "heading": "N",
                    "summary": "s",
                    "details": {
                        "steps": "[StepOutput(step='pwd', kind='tool', "
                        "depends_on=[], status='pending')]"
                    },
                },
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        app.screen.query_one("#query-input", TextArea).focus()
        await pilot.press("ctrl+t")
        await pilot.pause()
        inspector = app.screen.query_one("#inspector")
        for collapsible in inspector.query(Collapsible):
            collapsible.collapsed = False
        await pilot.pause()
        assert list(inspector.query(Collapsible))


async def test_status_extras_render_in_panel(fake_backend, make_app):
    """App-registered status extras render at the top of the panel."""
    app = make_app(status_extras=[lambda ctx: Static(f"Mode: {ctx.title}")])
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        extras = app.screen.query_one("#status-extras")
        texts = [str(static.render()) for static in extras.query(Static)]
        assert "Mode: Klea Test" in texts


async def test_status_extras_survive_state_update(fake_backend, make_app):
    """Extras persist while the streamed state body is rebuilt."""
    fake_backend.scripts = [
        [
            {
                "type": "state",
                "node": "Planner",
                "data": {"heading": "Plan", "display": "step 1"},
            },
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app(status_extras=[lambda ctx: Static("Access: read_only")])
    async with app.run_test() as pilot:
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        extras = app.screen.query_one("#status-extras")
        texts = [str(static.render()) for static in extras.query(Static)]
        assert "Access: read_only" in texts


async def test_status_extras_refresh_on_context(fake_backend, make_app):
    """A context event rebuilds the app slots (so a selector can update)."""

    def _render(ctx):
        chat = chats.get(f"{ctx.user_id}:{ctx.chat_id}", {})
        mode = (chat.get("context") or {}).get("requested", "none")
        return Static(f"Mode: {mode}")

    fake_backend.scripts = [
        [
            {"type": "context", "data": {"requested": "scientific"}},
            {"type": "complete", "message_for_user": "done"},
        ]
    ]
    app = make_app(status_extras=[_render])
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        extras = app.screen.query_one("#status-extras")
        assert "Mode: none" in [str(static.render()) for static in extras.query(Static)]
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)
        extras = app.screen.query_one("#status-extras")
        assert "Mode: scientific" in [
            str(static.render()) for static in extras.query(Static)
        ]


async def test_client_help_command_renders_locally(fake_backend, make_app):
    """A client ``/help`` renders the catalogue and starts no run."""
    fake_backend.commands = [_mode_metadata()]
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await _submit(pilot, app, "/help")
        await pilot.pause()

    texts = [message["text"] for message in _chat()["messages"]]
    assert any("Available commands" in text for text in texts)
    assert fake_backend.calls == []


async def test_sessions_command_opens_picker(fake_backend, make_app):
    """A client ``/sessions`` opens the session picker."""
    fake_backend.chats = [{"chat_id": "c1", "title": "A"}]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await _submit(pilot, app, "/sessions")
        await _settle(pilot, app)
        assert isinstance(app.screen, SessionPicker)

    assert fake_backend.calls == []


async def test_sessions_command_blocked_while_streaming(
    fake_backend, make_app, monkeypatch
):
    """``/sessions`` is refused while a run is streaming (I2)."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await _submit(pilot, app, "/sessions")
        await pilot.pause()
        assert not isinstance(app.screen, SessionPicker)
        assert app._worker is not None
        app._worker.cancel()
        await pilot.pause()


async def test_new_command_starts_a_fresh_chat(fake_backend, make_app):
    """A client ``/new`` switches to a fresh, empty chat."""
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await _submit(pilot, app, "/new")
        await _settle(pilot, app)
        assert app.ctx.chat_id != "c1"

    assert fake_backend.calls == []
    assert fake_backend.created == [app.ctx.chat_id]


async def test_new_command_blocked_while_streaming(fake_backend, make_app, monkeypatch):
    """``/new`` is refused while a run is streaming (I2)."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await _submit(pilot, app, "/new")
        await pilot.pause()
        assert app.ctx.chat_id == "c1"
        assert fake_backend.created == []
        assert app._worker is not None
        app._worker.cancel()
        await pilot.pause()


def _model_info() -> dict:
    """A two-role model config (chat + plan, both modifiable)."""
    return {
        "chat": {
            "model": "openai:gpt-4o",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        },
        "plan": {
            "model": "openai:gpt-4o",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        },
    }


async def test_model_command_opens_dialog(fake_backend, make_app):
    """A client ``/model`` opens the model dialog and forwards nothing."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        assert isinstance(app.screen, ModelDialog)

    assert fake_backend.calls == []


def test_no_ctrl_m_binding(make_app):
    """Ctrl+M is not bound; the dialog opens through /model."""
    app = make_app(chat_id="c1")
    keys = [
        binding.key if hasattr(binding, "key") else binding[0]
        for binding in app.BINDINGS
    ]
    assert "ctrl+m" not in keys


async def test_blocked_send_notification_mentions_model_command(make_app, monkeypatch):
    """A blocked send points at /model rather than Ctrl+M."""
    app = make_app(chat_id="c1")
    monkeypatch.setattr(app, "_setup_incomplete", lambda: True)
    notices: list[str] = []
    monkeypatch.setattr(
        app, "notify", lambda message, **kwargs: notices.append(message)
    )
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "hello")
        await _settle(pilot, app)
    assert any("/model" in message for message in notices)
    assert not any("Ctrl+M" in message for message in notices)


async def test_model_dialog_roles_are_compact(fake_backend, make_app):
    """Each role's editor sizes to its content (the button row is not 1fr)."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test(size=(100, 40)) as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        assert isinstance(app.screen, ModelDialog)
        # The per-role button row (a Horizontal) must not balloon the panel;
        # it is one button row, not a 1fr filler.
        for row in app.screen.query(Horizontal):
            assert row.size.height <= 3


async def test_model_dialog_save_promotes(fake_backend, make_app):
    """Saving writes every shown role; only a genuine change is promoted."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        assert isinstance(app.screen, ModelDialog)
        app.screen.query_one("#model-provider-chat", Input).value = "anthropic"
        app.screen.query_one("#model-model-chat", Input).value = "claude"
        await pilot.pause()
        app.screen.query_one("#model-save", Button).press()
        await _settle(pilot, app)

    assert fake_backend.model_overrides == [
        {
            "chat_id": "c1",
            "role": "chat",
            "payload": {"model": "anthropic:claude", "promote_default": True},
        },
        {
            "chat_id": "c1",
            "role": "plan",
            "payload": {"model": "openai:gpt-4o", "promote_default": False},
        },
    ]


async def test_model_dialog_reset(fake_backend, make_app):
    """Reset clears the role's per-chat override."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        app.screen.query_one("#model-reset-chat", Button).press()
        await _settle(pilot, app)

    assert fake_backend.model_clears == ["chat"]


async def test_model_dialog_use_for_all(fake_backend, make_app):
    """Use-for-all copies the model onto the other same-kind role."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        app.screen.query_one("#model-provider-chat", Input).value = "anthropic"
        app.screen.query_one("#model-model-chat", Input).value = "claude"
        await pilot.pause()
        app.screen.query_one("#model-useall-chat", Button).press()
        await pilot.pause()
        assert app.screen.query_one("#model-model-plan", Input).value == "claude"
        assert app.screen.query_one("#model-provider-plan", Input).value == "anthropic"


async def test_model_dialog_use_for_all_propagates_reasoning_effort(
    fake_backend, make_app
):
    """Use-for-all also copies the source role's reasoning effort."""
    info = _model_info_reasoning()
    info["plan"] = dict(info["chat"])
    fake_backend.model_info = info
    fake_backend.catalogue_capabilities = {
        "openai": {
            "gpt-5.6-sol": {
                "temperature": False,
                "reasoning": True,
                "reasoning_options": [
                    {"type": "effort", "values": ["low", "medium", "high"]}
                ],
            }
        }
    }
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        source = screen.query_one("#model-effort-chat", Select)
        assert source.display
        source.value = "high"
        await pilot.pause()
        screen.query_one("#model-useall-chat", Button).press()
        await pilot.pause()
        target = screen.query_one("#model-effort-plan", Select)
        assert target.value == "high"


def _model_info_reasoning() -> dict:
    """A single chat role whose model advertises reasoning-effort levels."""
    return {
        "chat": {
            "model": "openai:gpt-5.6-sol",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        }
    }


async def _open_model_dialog_settled(pilot, app) -> ModelDialog:
    """Open the model dialog and wait for its capability load to finish.

    The dialog fetches the catalogue and the per-provider capabilities in a
    worker, so the capability widgets are only shaped once that worker ran.
    Polling on the dialog's loaded roles keeps the wait bounded.
    """
    await _settle(pilot, app)
    await _submit(pilot, app, "/model")
    await _settle(pilot, app)
    screen = app.screen
    assert isinstance(screen, ModelDialog)
    for _ in range(30):
        if all(role in screen._capabilities for role in screen._roles):
            break
        await pilot.pause()
    return screen


async def test_model_dialog_shows_capability_note(fake_backend, make_app):
    """A model that rejects temperature shows the capability note."""
    fake_backend.model_info = _model_info()
    fake_backend.catalogue_capabilities = {
        "openai": {"gpt-4o": {"temperature": False, "reasoning": False}}
    }
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        # The note is only shown when ``capability_note`` returns text, which
        # it does for a model whose catalogue entry forbids temperature.
        assert screen.query_one("#model-caps-chat").display
        # No efforts advertised, so the selector stays hidden.
        assert not screen.query_one("#model-effort-chat", Select).display


async def test_model_dialog_effort_select_saves_variant(fake_backend, make_app):
    """The effort selector offers the advertised values and saves them."""
    fake_backend.model_info = _model_info_reasoning()
    fake_backend.catalogue_capabilities = {
        "openai": {
            "gpt-5.6-sol": {
                "temperature": False,
                "reasoning": True,
                "reasoning_options": [
                    {"type": "effort", "values": ["low", "medium", "high"]}
                ],
            }
        }
    }
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        effort = screen.query_one("#model-effort-chat", Select)
        assert effort.display
        assert [value for _label, value in effort._options] == [
            "",
            "low",
            "medium",
            "high",
        ]
        effort.value = "high"
        await pilot.pause()
        screen.query_one("#model-save", Button).press()
        await _settle(pilot, app)

    assert fake_backend.model_overrides == [
        {
            "chat_id": "c1",
            "role": "chat",
            "payload": {
                "model": "openai:gpt-5.6-sol#high",
                "promote_default": True,
            },
        }
    ]


def _model_info_reasoning_saved() -> dict:
    """A chat role whose saved model already carries the ``#high`` variant."""
    info = _model_info_reasoning()
    info["chat"]["model"] = "openai:gpt-5.6-sol#high"
    return info


async def test_model_dialog_effort_restored_on_reopen(fake_backend, make_app):
    """Reopening the dialog restores the saved effort into the selector."""
    fake_backend.model_info = _model_info_reasoning_saved()
    fake_backend.catalogue_capabilities = {
        "openai": {
            "gpt-5.6-sol": {
                "temperature": False,
                "reasoning": True,
                "reasoning_options": [
                    {"type": "effort", "values": ["low", "medium", "high"]}
                ],
            }
        }
    }
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        effort = screen.query_one("#model-effort-chat", Select)
        assert effort.display
        assert effort.value == "high"


async def test_model_dialog_effort_restored_without_catalogue(fake_backend, make_app):
    """An uncatalogued model still restores the saved effort variant."""
    fake_backend.model_info = _model_info_reasoning_saved()
    fake_backend.catalogue_capabilities = {}
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        effort = screen.query_one("#model-effort-chat", Select)
        assert effort.display
        assert effort.value == "high"


async def test_model_dialog_unknown_capabilities_hide_widgets(fake_backend, make_app):
    """An uncatalogued model shows neither widget and does not raise."""
    fake_backend.model_info = _model_info()
    fake_backend.catalogue_capabilities = {}
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        screen = await _open_model_dialog_settled(pilot, app)
        assert not screen.query_one("#model-caps-chat").display
        assert not screen.query_one("#model-effort-chat", Select).display


async def test_model_dialog_blocked_while_streaming(
    fake_backend, make_app, monkeypatch
):
    """``/model`` is refused while a run is streaming (I2)."""

    async def _blocking(query, chat_id, server_url, user_id="", **kwargs):
        yield {"type": "progress", "node": "n", "data": {"heading": "x"}}
        await asyncio.Event().wait()

    monkeypatch.setattr("klea_utils.api.sse.stream_events", _blocking)
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await pilot.pause()
        await _submit(pilot, app, "/model")
        await pilot.pause()
        assert not isinstance(app.screen, ModelDialog)
        assert app._worker is not None
        app._worker.cancel()
        await pilot.pause()


async def test_model_dialog_credentials_save(fake_backend, make_app):
    """Saving a key from the credentials dialog posts it to the server."""
    fake_backend.model_info = _model_info()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        app.screen.query_one("#model-keys", Button).press()
        await _settle(pilot, app)
        assert isinstance(app.screen, CredentialsDialog)
        app.screen.query_one("#cred-key-0", Input).value = "sk-test"
        app.screen.query_one("#cred-save-0", Button).press()
        await _settle(pilot, app)

    assert fake_backend.credentials_set == [
        {"provider": "openai", "secret": "sk-test", "endpoint": ""}
    ]


async def test_model_dialog_credentials_clear(fake_backend, make_app):
    """A stored key can be cleared from the credentials dialog."""
    fake_backend.model_info = _model_info()
    fake_backend.credentials = [
        {"provider": "openai", "endpoint": "", "masked": "sk-***"}
    ]
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/model")
        await _settle(pilot, app)
        app.screen.query_one("#model-keys", Button).press()
        await _settle(pilot, app)
        assert isinstance(app.screen, CredentialsDialog)
        app.screen.query_one("#cred-clear-0", Button).press()
        await _settle(pilot, app)

    assert fake_backend.credentials_cleared == [{"provider": "openai", "endpoint": ""}]


def _model_info_incomplete() -> dict:
    """A required chat role with no model configured."""
    return {"chat": {"model": "", "required": True, "credential": {}}}


def _model_info_missing_key() -> dict:
    """A required chat role whose provider has no stored credential."""
    return {
        "chat": {
            "model": "openai:gpt-4o",
            "required": True,
            "credential": {
                "provider": "openai",
                "requires_key": True,
                "source": "none",
            },
        }
    }


def _model_info_ready() -> dict:
    """A required chat role with a model and a resolved credential."""
    return {
        "chat": {
            "model": "openai:gpt-4o",
            "required": True,
            "credential": {
                "provider": "openai",
                "requires_key": True,
                "source": "env",
            },
        }
    }


async def test_send_blocked_when_model_missing(fake_backend, make_app):
    """A send is blocked while a required model is unset."""
    fake_backend.model_info = _model_info_incomplete()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "hi")
        await pilot.pause()

    assert fake_backend.calls == []


async def test_send_blocked_when_credential_missing(fake_backend, make_app):
    """A send is blocked while a required API key is unset."""
    fake_backend.model_info = _model_info_missing_key()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "hi")
        await pilot.pause()

    assert fake_backend.calls == []


async def test_send_allowed_when_configured(fake_backend, make_app):
    """A send proceeds once the required model and key are resolved."""
    fake_backend.model_info = _model_info_ready()
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "hi")
        await _settle(pilot, app)

    assert [call["query"] for call in fake_backend.calls] == ["hi"]


async def test_client_command_allowed_when_setup_incomplete(fake_backend, make_app):
    """A client command still runs while required models are missing."""
    fake_backend.model_info = _model_info_incomplete()
    fake_backend.commands = [_mode_metadata()]
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        await _submit(pilot, app, "/help")
        await pilot.pause()

    texts = [message["text"] for message in _chat()["messages"]]
    assert any("Available commands" in text for text in texts)
    assert fake_backend.calls == []


async def test_unknown_command_is_rejected_locally(fake_backend, make_app):
    """An unknown command renders an error and is never forwarded."""
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "/bogus")
        await pilot.pause()

    texts = [message["text"] for message in _chat()["messages"]]
    assert any("Unknown command" in text for text in texts)
    assert fake_backend.calls == []


async def test_server_command_is_forwarded(fake_backend, make_app):
    """A server command is forwarded to the graph as the query."""
    fake_backend.commands = [_mode_metadata()]
    fake_backend.scripts = [[{"type": "complete", "message_for_user": "ok"}]]
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await _submit(pilot, app, "/mode general")
        await _settle(pilot, app)

    assert fake_backend.calls[-1]["query"] == "/mode general"


async def test_autocomplete_lists_and_hides(fake_backend, make_app):
    """Typing ``/prefix`` shows matching commands; a non-command hides them."""
    fake_backend.commands = [_mode_metadata()]
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        field = app.screen.query_one("#query-input", TextArea)
        field.text = "/m"
        await pilot.pause()
        suggestions = app.screen.query_one("#command-suggestions", CommandSuggestions)
        assert suggestions.display is True
        assert [option.id for option in suggestions.options] == ["mode", "model"]

        field.text = "hi"
        await pilot.pause()
        assert suggestions.display is False


async def test_query_input_grows_then_caps(fake_backend, make_app):
    """The query input grows with its lines up to a capped height."""
    app = make_app()
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot, app)
        frame = app.screen.query_one(QueryInput)
        field = app.screen.query_one("#query-input", TextArea)
        field.text = "one line"
        await pilot.pause()
        short = frame.size.height
        # One row of vertical padding around the single-row entry.
        assert frame.styles.padding.top >= 1
        assert frame.styles.padding.bottom >= 1
        field.text = "\n".join(f"line {i}" for i in range(30))
        await pilot.pause()
        tall = frame.size.height
        assert short < tall
        assert field.size.height <= 8  # the entry caps...
        assert field.max_scroll_y > 0  # ...and scrolls past the cap


async def test_query_input_ctrl_j_inserts_newline(fake_backend, make_app):
    """Ctrl+J inserts a newline instead of submitting the query."""
    app = make_app()
    async with app.run_test() as pilot:
        await _settle(pilot, app)
        field = app.screen.query_one("#query-input", TextArea)
        field.focus()
        field.text = "a"
        await pilot.press("ctrl+j")
        await pilot.pause()
        assert field.text.count("\n") == 1
        assert fake_backend.calls == []


async def test_plan_entries_append_once_and_re_present_is_idempotent(
    fake_backend, make_app
):
    """A review ask appends its plan entries once, even when re-presented."""
    ask = {
        "kind": "review",
        "headline": "Approve this plan (2 steps)",
        "question": "Approve, request changes, or cancel.",
        "sections": [{"title": "Plan", "body": "[ ] Step 1: fetch\n[ ] Step 2: write"}],
        "interrupt_id": "i1",
    }
    fake_backend.scripts = [
        [{"type": "interrupt", "data": ask}],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)

        def plan_entry_counts():
            messages = [
                message for message in _chat()["messages"] if message["role"] == "plan"
            ]
            return len(messages), len(app.screen.query(".message-plan"))

        # Presenting the ask appends one headline entry and one per section.
        assert plan_entry_counts() == (2, 2)
        # Re-presenting the same interrupt appends nothing new.
        await app.append_plan_entries(ask)
        await _settle(pilot, app)
        assert plan_entry_counts() == (2, 2)
        app.screen.query_one("#hitl-approve", Button).press()
        await _settle(pilot, app)


async def test_permission_decision_appends_once_and_repeat_is_ignored(
    fake_backend, make_app
):
    """A path-permission answer appends one decision row; a repeat adds none."""
    from klea_utils.ui.tui.components import hitl as hitl_module
    from textual.widgets import RadioButton

    ask = {
        "kind": "permission",
        "question": "Approve this path?",
        "requests": [
            {
                "kind": "outside",
                "path": "/tmp/x",
                "directory": "/tmp",
                "tool": "read_file",
                "argument": "path",
            }
        ],
        "interrupt_id": "p1",
    }
    fake_backend.scripts = [
        [{"type": "interrupt", "data": ask}],
        [{"type": "complete", "message_for_user": "done"}],
    ]
    app = make_app()
    async with app.run_test() as pilot:
        await _submit(pilot, app, "go")
        await _settle(pilot, app)
        # Allow once (the ask defaults to deny), then submit the ask.
        app.screen.query_one("#perm-0-once", RadioButton).value = True
        await pilot.pause()
        app.screen.query_one("#perm-submit", Button).press()
        await _settle(pilot, app)

        messages = _chat()["messages"]
        decision_rows = [
            message
            for message in messages
            if message["role"] == "user" and "Allowed once" in message["text"]
        ]
        # The answer mirrors into the transcript exactly once.
        assert len(decision_rows) == 1
        message_count = len(messages)
        call_count = len(fake_backend.calls)
        # A repeated decision finds no live panel and a consumed interrupt, so
        # it appends nothing and resumes nothing.
        app._on_hitl_decided(
            hitl_module.HitlDecisionPanel.Decided(
                hitl_module.HitlDecision(None, cancel=True)
            )
        )
        await pilot.pause()
        assert len(_chat()["messages"]) == message_count
        assert len(fake_backend.calls) == call_count


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
