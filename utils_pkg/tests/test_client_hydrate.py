#!/usr/bin/env python3
"""
Tests for the NiceGUI server-API client hydration.

``hydrate_chats`` populates the in-memory chat store from the server, and
must re-present a paused thread's HITL ask (ADR-0046) so a reloaded page
renders the form instead of a dead chat.

File: tests/test_client_hydrate.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from typing import cast

import httpx
import pytest
from klea_utils.ui import client
from klea_utils.ui.state import chats

#: Stored UI events the fake server returns for ``/events`` (query marker +
#: an inspect entry + a status section).
_EVENTS = [
    {"type": "query", "text": "hello", "stamp": "10:00:00"},
    {
        "type": "inspect",
        "node": "Plan",
        "data": {"heading": "Plan", "summary": "1 step", "details": {}},
    },
    {
        "type": "state",
        "node": "Plan",
        "data": {
            "key": "plan",
            "heading": "Plan",
            "display": "[x] Step 1",
            "summary": "1 step",
            "preformatted": True,
        },
    },
]

#: Checkpointed cumulative token totals the fake server projects.
_USAGE = {
    "input_tokens": 5,
    "output_tokens": 3,
    "total_tokens": 8,
    "cached_tokens": 2,
}


@pytest.fixture(autouse=True)
def _clear_chats():
    chats.clear()
    yield
    chats.clear()


def _handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if url.endswith("/chat/u") and request.method == "GET":
        return httpx.Response(
            200,
            json=[
                {
                    "chat_id": "c1",
                    "title": "C1",
                    "created_at": 0,
                    "preview": "show me X",
                }
            ],
        )
    if url.endswith("/chat/u/c1/messages"):
        return httpx.Response(200, json=[])
    if url.endswith("/chat/u/c1/events"):
        return httpx.Response(200, json=_EVENTS)
    if url.endswith("/chat/u/c1/context"):
        return httpx.Response(
            200,
            json={
                "context": None,
                "pending_interrupt": {
                    "kind": "input",
                    "questions": [{"step_number": 1, "question": "which file?"}],
                    "interrupt_id": "i1",
                },
                "usage": _USAGE,
            },
        )
    return httpx.Response(404)


@pytest.fixture
def _mock_client(monkeypatch):
    """Patch the client's httpx client with a recording MockTransport."""
    real = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(client.httpx, "AsyncClient", _factory)


async def test_pending_interrupt_is_hydrated(_mock_client):
    """A pending interrupt sets the ask and the awaiting_input turn status."""
    await client.hydrate_chats("http://backend", "u")

    chat = chats["u:c1"]
    assert chat["interrupt"]["interrupt_id"] == "i1"
    assert chat["interrupt"]["questions"][0]["question"] == "which file?"
    assert chat["turn_status"] == {"kind": "awaiting_input"}


async def test_no_pending_interrupt_leaves_idle(monkeypatch):
    """Without a pending interrupt the chat stays idle."""
    real = httpx.AsyncClient

    def _idle_handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/context"):
            return httpx.Response(
                200, json={"context": None, "pending_interrupt": None}
            )
        return _handler(request)

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_idle_handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(client.httpx, "AsyncClient", _factory)
    await client.hydrate_chats("http://backend", "u")

    chat = chats["u:c1"]
    assert "interrupt" not in chat
    assert chat["turn_status"] == {"kind": "idle"}


def _install_transcript_server(
    monkeypatch: pytest.MonkeyPatch, messages: list[dict]
) -> None:
    """Route client HTTP calls to a server with *messages* and no ask."""
    real = httpx.AsyncClient

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/chat/u":
            return httpx.Response(
                200,
                json=[{"chat_id": "c1", "title": "C1", "created_at": 0}],
            )
        if path == "/chat/u/c1/messages":
            return httpx.Response(200, json=messages)
        if path == "/chat/u/c1/events":
            return httpx.Response(200, json=[])
        if path == "/chat/u/c1/context":
            return httpx.Response(
                200, json={"context": None, "pending_interrupt": None}
            )
        return httpx.Response(404)

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(_handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(client.httpx, "AsyncClient", _factory)


async def test_unanswered_turn_is_restored_resumable(monkeypatch):
    """An unanswered final user turn hydrates as a resumable error."""
    _install_transcript_server(
        monkeypatch,
        [
            {
                "role": "user",
                "content": "hello",
                "metadata": None,
                "created_at": 0,
            }
        ],
    )
    await client.hydrate_chats("http://backend", "u")

    chat = chats["u:c1"]
    assert "interrupt" not in chat
    assert chat["turn_status"]["kind"] == "error"
    assert chat["turn_status"]["resumable"] is True
    assert chat["turn_status"]["message"]


async def test_completed_turn_is_not_restored_resumable(monkeypatch):
    """A completed transcript stays idle rather than resumable."""
    _install_transcript_server(
        monkeypatch,
        [
            {
                "role": "user",
                "content": "hello",
                "metadata": None,
                "created_at": 0,
            },
            {
                "role": "assistant",
                "content": "hi",
                "metadata": None,
                "created_at": 0,
            },
        ],
    )
    await client.hydrate_chats("http://backend", "u")

    chat = chats["u:c1"]
    assert chat["turn_status"] == {"kind": "idle"}
    assert not chat["turn_status"].get("resumable")


async def test_events_are_replayed_into_the_panes(_mock_client):
    """Stored events rebuild the inspector/status panes on hydration."""
    await client.hydrate_chats("http://backend", "u")

    chat = chats["u:c1"]
    # The query marker opens the section; the inspect entry follows it, and
    # the state event fills the status-pane section.
    entries = cast(list[dict], chat["inspector_entries"])
    assert [e["type"] for e in entries] == ["query", "inspect"]
    assert entries[0]["text"] == "hello"
    assert entries[1]["heading"] == "Plan"
    sections = cast(dict, chat["state_sections"])
    assert sections["plan"]["display"] == "[x] Step 1"


async def test_usage_is_hydrated_from_the_checkpoint(_mock_client):
    """The checkpointed token totals seed ``token_usage`` (ADR-0032 update)."""
    await client.hydrate_chats("http://backend", "u")

    assert chats["u:c1"]["token_usage"] == _USAGE


async def test_session_preview_is_hydrated(_mock_client):
    """The server's first-query preview reaches the chat cache."""
    await client.hydrate_chats("http://backend", "u")

    assert chats["u:c1"]["preview"] == "show me X"


class _TwoChatServer:
    """Fake server with two chats; records every requested path (issue 248)."""

    def __init__(self) -> None:
        self.paths: list[str] = []
        self.fail_messages = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/chat/u":
            return httpx.Response(
                200,
                json=[
                    {"chat_id": "c1", "title": "C1", "created_at": 0},
                    {"chat_id": "c2", "title": "C2", "created_at": 0},
                ],
            )
        if path.endswith("/messages"):
            if self.fail_messages:
                return httpx.Response(500)
            chat_id = path.split("/")[3]
            return httpx.Response(
                200,
                json=[
                    {
                        "role": "user",
                        "content": f"hello from {chat_id}",
                        "metadata": None,
                        "created_at": 0,
                    }
                ],
            )
        if path.endswith("/events"):
            return httpx.Response(200, json=_EVENTS)
        if path == "/chat/u/c2/context":
            # A pending ask on the chat that is not opened at startup.
            return httpx.Response(
                200,
                json={
                    "context": None,
                    "pending_interrupt": {"kind": "input", "interrupt_id": "i2"},
                },
            )
        if path.endswith("/context"):
            return httpx.Response(
                200, json={"context": None, "pending_interrupt": None}
            )
        return httpx.Response(404)

    def loaded(self, part: str) -> list[str]:
        """Return the chat ids whose *part* (messages/events) was requested."""
        return [p.split("/")[3] for p in self.paths if p.endswith(f"/{part}")]


@pytest.fixture
def two_chat_server(monkeypatch) -> _TwoChatServer:
    server = _TwoChatServer()
    real = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(server.handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(client.httpx, "AsyncClient", _factory)
    return server


class TestLazyHydration:
    """A lazy startup loads only the open chat's history (issue 248)."""

    async def test_default_still_loads_every_chat(self, two_chat_server):
        await client.hydrate_chats("http://backend", "u")

        assert two_chat_server.loaded("messages") == ["c1", "c2"]
        assert "history_pending" not in chats["u:c2"]

    async def test_lazy_loads_only_the_open_chat(self, two_chat_server):
        await client.hydrate_chats(
            "http://backend", "u", lazy=True, active_chat_id="c1"
        )

        assert two_chat_server.loaded("messages") == ["c1"]
        assert two_chat_server.loaded("events") == ["c1"]
        assert chats["u:c1"]["messages"][0]["text"] == "hello from c1"
        assert "history_pending" not in chats["u:c1"]
        other = chats["u:c2"]
        assert other["history_pending"] is True
        assert other["messages"] == []
        # The cheap per-chat context still loads, so the chat list can flag
        # the ask pending on a chat that is not open.
        assert two_chat_server.loaded("context") == ["c1", "c2"]
        assert other["turn_status"] == {"kind": "awaiting_input"}
        assert other["name"] == "C2"

    async def test_lazy_new_chat_loads_no_history(self, two_chat_server):
        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")

        assert two_chat_server.loaded("messages") == []
        assert two_chat_server.loaded("events") == []
        assert chats["u:c1"]["history_pending"] is True
        assert chats["u:c2"]["history_pending"] is True

    async def test_opening_a_pending_chat_loads_it_once(self, two_chat_server):
        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")

        assert await client.hydrate_chat_history("http://backend", "u", "c2")
        chat = chats["u:c2"]
        assert chat["messages"][0]["text"] == "hello from c2"
        assert [e["type"] for e in cast(list[dict], chat["inspector_entries"])] == [
            "query",
            "inspect",
        ]
        assert "history_pending" not in chat
        # A second open does not fetch or replay the events again.
        assert not await client.hydrate_chat_history("http://backend", "u", "c2")
        assert two_chat_server.loaded("messages") == ["c2"]
        assert len(chat["inspector_entries"]) == 2

    async def test_concurrent_opens_load_once(self, two_chat_server):
        import asyncio

        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")

        results = await asyncio.gather(
            client.hydrate_chat_history("http://backend", "u", "c2"),
            client.hydrate_chat_history("http://backend", "u", "c2"),
        )

        assert sorted(results) == [False, True]
        assert two_chat_server.loaded("events") == ["c2"]
        assert len(chats["u:c2"]["inspector_entries"]) == 2

    async def test_failed_load_is_retried_on_the_next_open(self, two_chat_server):
        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")
        two_chat_server.fail_messages = True

        assert not await client.hydrate_chat_history("http://backend", "u", "c2")
        assert chats["u:c2"]["history_pending"] is True
        assert chats["u:c2"]["inspector_entries"] == []

        two_chat_server.fail_messages = False
        assert await client.hydrate_chat_history("http://backend", "u", "c2")
        assert chats["u:c2"]["messages"][0]["text"] == "hello from c2"

    async def test_repeat_hydration_does_not_unload_an_opened_chat(
        self, two_chat_server
    ):
        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")
        await client.hydrate_chat_history("http://backend", "u", "c2")

        await client.hydrate_chats("http://backend", "u", lazy=True, active_chat_id="")

        assert "history_pending" not in chats["u:c2"]
        assert not await client.hydrate_chat_history("http://backend", "u", "c2")
        assert len(chats["u:c2"]["inspector_entries"]) == 2

    async def test_unknown_or_local_chat_is_not_fetched(self, two_chat_server):
        assert not await client.hydrate_chat_history("http://backend", "u", "nope")
        assert two_chat_server.paths == []
