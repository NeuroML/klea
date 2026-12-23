#!/usr/bin/env python3
"""
Tests for the Agent chat API router (app-owned chat contract).

File: tests/test_chat_api.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import logging
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

# https://www.python-httpx.org/advanced/transports/#asgi-transport
# Talk to FastAPI in-process without a real server.
# httpx.AsyncClient is needed over TestClient so
# streaming responses can be consumed via
# ``client.stream()`` + ``aiter_lines()``.
from klea_agent.api.chat import create_chat_router
from klea_utils.api.runs import ActiveRunRegistry
from klea_utils.api.sessions_db import SessionStore


@pytest.fixture
def app(tmp_path):
    """Create a minimal FastAPI app with mock graph and real SessionStore."""
    _app = FastAPI()
    _app.state.is_ready = True
    _app.state.chat_sessions = SessionStore(str(tmp_path / "sessions.db"))
    _app.state.active_runs = ActiveRunRegistry()

    mock_graph = AsyncMock()
    mock_graph.run_graph_invoke.return_value = "mock answer"

    async def _astream_events(
        query, thread_id, *, extra_state=None, context=None, configurable=None
    ):
        yield {"type": "progress", "node": "Mocking"}
        # Emit the same session-context event the real graph's streamer
        # produces from state (ADR-0032), so the endpoint plumbing
        # passthrough is exercised end-to-end.
        requested = (extra_state or {}).get("mode", {}).get("requested", "general")
        yield {"type": "context", "data": {"mode": requested}}
        yield {"type": "complete", "message_for_user": "mock answer"}

    mock_graph.run_graph_astream_events = _astream_events

    _app.state.graph = mock_graph
    _app.include_router(create_chat_router())
    yield _app
    _app.state.chat_sessions.close()


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as _client:
        yield _client


class TestChat:
    """Chat endpoint tests for the agent chat contract."""

    def setup_method(self):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    async def test_query(self, client, app):
        """POST /query calls run_graph_invoke and returns the result."""
        self.logger.info("POST /query with valid payload")
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "test-chat", "user_id": "test-user"},
        )
        self.logger.info(f"Status: {response.status_code}, body: {response.json()}")
        assert response.status_code == 200
        assert response.json() == {"result": "mock answer"}
        app.state.graph.run_graph_invoke.assert_awaited_once_with(
            "hello",
            "user_test-user:chat_test-chat",
            extra_state={},
            context={"model_overrides": {}},
            configurable={"chat_name": "Test Chat", "chat_id": "test-chat"},
        )
        self.logger.info("Verified run_graph_invoke was called with correct args")

    async def test_query_reuses_session(self, client, app):
        """Same chat_id/user_id does not raise."""
        self.logger.info("First request (creates session)")
        await client.post(
            "/query", json={"query": "first", "chat_id": "s1", "user_id": "u1"}
        )

        self.logger.info("Second request with same chat_id/user_id")
        resp2 = await client.post(
            "/query", json={"query": "second", "chat_id": "s1", "user_id": "u1"}
        )
        self.logger.info(f"Second request status: {resp2.status_code}")
        assert resp2.status_code == 200

    async def test_query_error_returns_500(self, app, client):
        """Graph error surfaces as an HTTP 500."""
        self.logger.info("Injecting error into run_graph_invoke")
        app.state.graph.run_graph_invoke.side_effect = Exception("boom")

        self.logger.info("POST /query with broken graph")
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "test", "user_id": "test-user"},
        )
        self.logger.info(f"Status: {response.status_code}")
        assert response.status_code == 500

    async def test_query_when_not_ready(self, app, client):
        """POST /query returns 503 before the server is ready."""
        app.state.is_ready = False
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "test", "user_id": "test-user"},
        )
        assert response.status_code == 503

    async def test_query_stream_events(self, client):
        """POST /query/stream yields SSE frames."""
        self.logger.info("POST /query/stream with valid payload")
        async with client.stream(
            "POST",
            "/query/stream",
            json={"query": "hello", "chat_id": "test-chat", "user_id": "test-user"},
        ) as response:
            assert response.status_code == 200
            content_type = response.headers["content-type"]
            self.logger.info(
                f"Stream status: {response.status_code}, content-type: {content_type}"
            )
            assert content_type.startswith("text/event-stream")

            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        data_frames = [ln for ln in lines if ln.startswith("data: ")]
        self.logger.info(f"Got {len(data_frames)} data frames from stream")

        events = [json.loads(f[6:]) for f in data_frames]
        self.logger.info(f"First event: {events[0]}")
        self.logger.info(f"Last event: {events[-1]}")

        assert len(data_frames) >= 2
        assert events[0] == {"type": "progress", "node": "Mocking"}
        assert events[-1] == {"type": "complete", "message_for_user": "mock answer"}
        self.logger.info("Streaming events match expected structure")

    def test_extra_state_omits_mode_when_not_requested(self):
        """Omitting mode leaves the checkpointed Mode intact."""
        from klea_agent.api.chat import ChatPayload, _extra_state

        payload = ChatPayload(query="q", chat_id="c")
        assert payload.mode is None
        assert _extra_state(payload) == {}

    def test_extra_state_forwards_explicit_mode(self):
        """An explicit mode request is forwarded unchanged."""
        from klea_agent.api.chat import ChatPayload, _extra_state

        for mode in ("general", "scientific"):
            payload = ChatPayload(query="q", chat_id="c", mode=mode)
            assert _extra_state(payload) == {"mode": {"requested": mode}}

    async def test_query_passes_requested_mode(self, client, app):
        """POST /query forwards the payload mode as graph initial state."""
        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-mode",
                "user_id": "u",
                "mode": "scientific",
            },
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-mode",
            extra_state={"mode": {"requested": "scientific"}},
            context={"model_overrides": {}},
            configurable={"chat_name": "C Mode", "chat_id": "c-mode"},
        )

    async def test_query_passes_client_context(self, client, app, tmp_path):
        """POST /query forwards a loopback client context as runtime context."""
        cwd = tmp_path / "project"
        cwd.mkdir()

        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-ctx",
                "user_id": "u",
                "client_context": {"cwd": str(cwd), "env": {"A": "1"}},
            },
        )

        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-ctx",
            extra_state={},
            context={
                "model_overrides": {},
                "client_context": {
                    "cwd": str(cwd.resolve()),
                    "env": {"A": "1"},
                    "interpreter": None,
                    "stores_config": None,
                    "disabled_stores": [],
                },
            },
            configurable={"chat_name": "C Ctx", "chat_id": "c-ctx"},
        )

    async def test_client_context_rejected_from_non_loopback(self, app, tmp_path):
        """A non-loopback peer cannot supply a client context."""
        cwd = tmp_path / "project"
        cwd.mkdir()
        transport = ASGITransport(app=app, client=("10.0.0.1", 1))

        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as other_client:
            response = await other_client.post(
                "/query",
                json={
                    "query": "hello",
                    "chat_id": "c-remote",
                    "user_id": "u",
                    "client_context": {"cwd": str(cwd)},
                },
            )

        assert response.status_code == 403

    async def test_query_passes_access_level(self, client, app):
        """POST /query forwards an explicit access_level override (ADR-0037)."""
        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-access",
                "user_id": "u",
                "access_level": "read_only",
            },
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-access",
            extra_state={"access_level": "read_only"},
            context={"model_overrides": {}},
            configurable={"chat_name": "C Access", "chat_id": "c-access"},
        )

    async def test_query_rejects_unknown_access_level(self, client):
        """An invalid access level is rejected by the payload schema."""
        response = await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-bad",
                "user_id": "u",
                "access_level": "god_mode",
            },
        )
        assert response.status_code == 422

    async def test_query_passes_stored_model_overrides(self, client, app):
        """Stored per-chat model overrides ride the Runtime context (ADR-0033)."""
        store: SessionStore = app.state.chat_sessions
        store.create_chat("test-user", "ov-chat")
        store.set_override(
            "test-user",
            "ov-chat",
            "chat",
            {"model": "ollama:qwen3", "temperature": 0.5},
        )

        await client.post(
            "/query",
            json={"query": "hello", "chat_id": "ov-chat", "user_id": "test-user"},
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_test-user:chat_ov-chat",
            extra_state={},
            context={
                "model_overrides": {
                    "chat": {"model": "ollama:qwen3", "temperature": 0.5}
                }
            },
            configurable={"chat_name": "Ov Chat", "chat_id": "ov-chat"},
        )

    async def test_query_stream_emits_context_event(self, client):
        """POST /query/stream surfaces the graph's ``context`` event."""
        async with client.stream(
            "POST",
            "/query/stream",
            json={
                "query": "hello",
                "chat_id": "c-ctx",
                "user_id": "u",
                "mode": "scientific",
            },
        ) as response:
            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        events = [json.loads(f[6:]) for f in lines if f.startswith("data: ")]
        context_events = [e for e in events if e.get("type") == "context"]
        assert context_events, "expected at least one context event"
        assert context_events[0]["data"]["mode"] == "scientific"

    async def test_query_stream_error_yields_error_event(self, app, client):
        """Graph error during streaming yields an error SSE event."""
        self.logger.info("Injecting error into run_graph_astream_events")

        async def _broken_stream(
            query, thread_id, *, extra_state=None, context=None, configurable=None
        ):
            raise RuntimeError("stream broken")
            yield  # pragma: no cover

        app.state.graph.run_graph_astream_events = _broken_stream
        self.logger.debug("Replaced stream method with broken one")

        self.logger.info("POST /query/stream with broken graph")
        async with client.stream(
            "POST",
            "/query/stream",
            json={"query": "hello", "chat_id": "test", "user_id": "test-user"},
        ) as response:
            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        data_frames = [ln for ln in lines if ln.startswith("data: ")]
        events = [json.loads(f[6:]) for f in data_frames]
        self.logger.info(f"Got error event: {events[-1]}")
        assert events[-1] == {
            "type": "error",
            "message": "stream broken",
            "error_type": "RuntimeError",
            "node": "",
            "resumable": True,
        }

    async def test_query_stream_error_stores_only_user_turn(self, app, client):
        """A failed run still records the user turn (retryable), not an answer."""
        self.logger.info("Injecting error into run_graph_astream_events")

        async def _broken_stream(
            query, thread_id, *, extra_state=None, context=None, configurable=None
        ):
            raise RuntimeError("stream broken")
            yield  # pragma: no cover

        app.state.graph.run_graph_astream_events = _broken_stream

        self.logger.info("POST /query/stream with broken graph")
        async with client.stream(
            "POST",
            "/query/stream",
            json={"query": "hello", "chat_id": "err-chat", "user_id": "err-user"},
        ) as response:
            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        data_frames = [ln for ln in lines if ln.startswith("data: ")]
        events = [json.loads(f[6:]) for f in data_frames]
        assert events[-1]["type"] == "error"

        store: SessionStore = app.state.chat_sessions
        messages = store.get_messages("err-user", "err-chat")
        self.logger.info(f"Messages stored after error: {messages}")
        assert [m["role"] for m in messages] == ["user"]
        assert messages[0]["content"] == "hello"

    async def test_query_stream_resume_invokes_none_input(self, app, client):
        """POST /query/stream with resume=true invokes the graph with None."""
        seen: dict = {}

        async def _capture(
            query, thread_id, *, extra_state=None, context=None, configurable=None
        ):
            seen["query"] = query
            yield {"type": "complete", "message_for_user": "resumed answer"}

        app.state.graph.run_graph_astream_events = _capture

        async with client.stream(
            "POST",
            "/query/stream",
            json={"chat_id": "r1", "user_id": "u", "resume": True},
        ) as response:
            async for _ in response.aiter_lines():
                pass

        assert seen["query"] is None
        # Resume does not write a user row; the assistant row is written.
        store: SessionStore = app.state.chat_sessions
        assert [m["role"] for m in store.get_messages("u", "r1")] == ["assistant"]

    async def test_query_stream_requires_query_unless_resume(self, client):
        """A stream request with no query and no resume flag is rejected."""
        response = await client.post(
            "/query/stream", json={"chat_id": "c", "user_id": "u"}
        )
        assert response.status_code == 422

    async def test_query_resume_invokes_none(self, client, app):
        """POST /query with resume=true invokes the graph with None."""
        response = await client.post(
            "/query", json={"chat_id": "r1", "user_id": "u", "resume": True}
        )
        assert response.status_code == 200
        assert response.json() == {"result": "mock answer"}
        app.state.graph.run_graph_invoke.assert_awaited_once_with(
            None,
            "user_u:chat_r1",
            extra_state={},
            context={"model_overrides": {}},
            configurable={"chat_name": "R1", "chat_id": "r1"},
        )

    async def test_query_rejects_query_with_resume(self, client):
        """A resume request carrying a query is rejected by the payload schema."""
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "c", "user_id": "u", "resume": True},
        )
        assert response.status_code == 422

    async def test_query_stream_rejects_query_with_resume(self, client):
        """The streaming resume also rejects a query."""
        response = await client.post(
            "/query/stream",
            json={"query": "hello", "chat_id": "c", "user_id": "u", "resume": True},
        )
        assert response.status_code == 422

    @pytest.mark.parametrize(
        "extra",
        [
            {"interrupt_response": {"answers": ["a"]}, "resume": True},
            {"query": "hi", "interrupt_response": {"answers": ["a"]}},
            {"interrupt_response": {"answers": ["a"]}, "interrupt_cancel": True},
            {"resume": True, "interrupt_id": "i1"},
        ],
    )
    async def test_query_rejects_bad_interrupt_payloads(self, client, extra):
        """Only one action may be set, and only a plain query carries text."""
        response = await client.post(
            "/query", json={"chat_id": "c", "user_id": "u", **extra}
        )
        assert response.status_code == 422

    async def test_query_passes_interrupt_answer(self, client, monkeypatch):
        """The interrupt answer fields are forwarded to chat_core.run_query."""
        from klea_utils.api import chat_core

        captured: dict = {}

        async def _fake_run_query(request, **kwargs):
            captured.update(kwargs)
            return "ok"

        monkeypatch.setattr(chat_core, "run_query", _fake_run_query)
        response = await client.post(
            "/query",
            json={
                "chat_id": "c",
                "user_id": "u",
                "interrupt_response": {"answers": ["a.txt"]},
                "interrupt_id": "i1",
            },
        )
        assert response.status_code == 200
        assert captured["interrupt_response"] == {"answers": ["a.txt"]}
        assert captured["interrupt_id"] == "i1"
        assert captured["interrupt_cancel"] is False

    async def test_query_stream_passes_interrupt_cancel(self, client, monkeypatch):
        """The interrupt cancel flag is forwarded to chat_core.stream_response."""
        from fastapi.responses import StreamingResponse
        from klea_utils.api import chat_core

        captured: dict = {}

        async def _fake_stream(request, **kwargs):
            captured.update(kwargs)

            async def _empty():
                yield "data: {}\n\n"

            return StreamingResponse(_empty(), media_type="text/event-stream")

        monkeypatch.setattr(chat_core, "stream_response", _fake_stream)
        response = await client.post(
            "/query/stream",
            json={"chat_id": "c", "user_id": "u", "interrupt_cancel": True},
        )
        assert response.status_code == 200
        assert captured["interrupt_cancel"] is True
        assert captured["interrupt_response"] is None

    async def test_query_error_stores_only_user_turn(self, app, client):
        """A failed /query still records the user turn (retryable), not an answer."""
        self.logger.info("Injecting error into run_graph_invoke")
        app.state.graph.run_graph_invoke.side_effect = Exception("boom")

        self.logger.info("POST /query with broken graph")
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "err-chat", "user_id": "err-user"},
        )
        assert response.status_code == 500

        store: SessionStore = app.state.chat_sessions
        messages = store.get_messages("err-user", "err-chat")
        self.logger.info(f"Messages stored after error: {messages}")
        assert [m["role"] for m in messages] == ["user"]
        assert messages[0]["content"] == "hello"

    async def test_query_cancel_no_active_run_is_204(self, client):
        """POST /query/cancel with no active run is an idempotent 204."""
        response = await client.post(
            "/query/cancel", json={"chat_id": "c", "user_id": "u"}
        )
        assert response.status_code == 204

    async def test_query_cancel_rejects_bad_chat_id(self, client):
        """A chat_id containing ':' is rejected by the payload schema."""
        response = await client.post(
            "/query/cancel", json={"chat_id": "a:b", "user_id": "u"}
        )
        assert response.status_code == 422

    async def test_query_maps_options_through_option_table(self, client, app):
        """POST /query maps an ``options`` mode entry into graph extra state."""
        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-opt-mode",
                "user_id": "u",
                "options": {"mode": "scientific"},
            },
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-opt-mode",
            extra_state={"mode": {"requested": "scientific"}},
            context={"model_overrides": {}},
            configurable={"chat_name": "C Opt Mode", "chat_id": "c-opt-mode"},
        )

    async def test_query_maps_access_level_option(self, client, app):
        """An ``options`` access_level entry maps to the state access level."""
        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-opt-access",
                "user_id": "u",
                "options": {"access_level": "read_only"},
            },
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-opt-access",
            extra_state={"access_level": "read_only"},
            context={"model_overrides": {}},
            configurable={"chat_name": "C Opt Access", "chat_id": "c-opt-access"},
        )

    async def test_query_options_override_sugar_fields(self, client, app):
        """An ``options`` entry beats the equivalent mode/access_level field."""
        await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-opt-override",
                "user_id": "u",
                "mode": "general",
                "access_level": "read_only",
                "options": {"mode": "scientific", "access_level": "full"},
            },
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_u:chat_c-opt-override",
            extra_state={
                "mode": {"requested": "scientific"},
                "access_level": "full",
            },
            context={"model_overrides": {}},
            configurable={"chat_name": "C Opt Override", "chat_id": "c-opt-override"},
        )

    async def test_query_rejects_unknown_option(self, client):
        """An unknown option is a 422 naming the offending key."""
        response = await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-opt-bad-key",
                "user_id": "u",
                "options": {"temperature": 0.5},
            },
        )
        assert response.status_code == 422
        assert "temperature" in str(response.json())

    async def test_query_rejects_bad_option_value(self, client):
        """A value the option table rejects is a 422 naming the option."""
        response = await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-opt-bad-value",
                "user_id": "u",
                "options": {"mode": "verbose"},
            },
        )
        assert response.status_code == 422
        assert "mode" in str(response.json())

    @pytest.mark.parametrize(
        "extra",
        [
            {"resume": True},
            {"interrupt_response": {"answers": ["a"]}, "interrupt_id": "i1"},
            {"interrupt_cancel": True},
        ],
    )
    async def test_query_rejects_options_with_action(self, client, extra):
        """Options cannot be combined with resume or an interrupt action."""
        response = await client.post(
            "/query",
            json={
                "chat_id": "c-opt-action",
                "user_id": "u",
                "options": {"mode": "general"},
                **extra,
            },
        )
        assert response.status_code == 422

    async def test_query_empty_options_counts_as_absent(self, client, app):
        """An empty ``options`` mapping is accepted alongside a resume."""
        response = await client.post(
            "/query",
            json={
                "chat_id": "c-opt-empty",
                "user_id": "u",
                "resume": True,
                "options": {},
            },
        )
        assert response.status_code == 200
        assert response.json() == {"result": "mock answer"}

    async def test_query_stream_forwards_options(self, client):
        """POST /query/stream maps an ``options`` mode entry into the run."""
        async with client.stream(
            "POST",
            "/query/stream",
            json={
                "query": "hello",
                "chat_id": "c-opt-stream",
                "user_id": "u",
                "options": {"mode": "scientific"},
            },
        ) as response:
            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        events = [json.loads(f[6:]) for f in lines if f.startswith("data: ")]
        context_events = [e for e in events if e.get("type") == "context"]
        assert context_events, "expected at least one context event"
        assert context_events[0]["data"]["mode"] == "scientific"

    async def test_query_stream_rejects_unknown_option(self, client):
        """POST /query/stream rejects an unknown option with a 422."""
        response = await client.post(
            "/query/stream",
            json={
                "query": "hello",
                "chat_id": "c-opt-stream-bad",
                "user_id": "u",
                "options": {"temperature": 0.5},
            },
        )
        assert response.status_code == 422
        assert "temperature" in str(response.json())
