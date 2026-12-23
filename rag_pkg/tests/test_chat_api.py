#!/usr/bin/env python3
"""
Tests for the RAG chat API router (app-owned chat contract).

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
from klea_rag.api.chat import create_chat_router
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
    """Chat endpoint tests for the RAG chat contract."""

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
            configurable={"chat_name": "Test Chat", "chat_id": "test-chat"},
            extra_state=None,
            context={"model_overrides": {}},
        )
        self.logger.info("Verified run_graph_invoke was called with correct args")

    async def test_query_passes_stored_model_overrides(self, client, app):
        """Stored per-chat model overrides ride the Runtime context (ADR-0033)."""
        store: SessionStore = app.state.chat_sessions
        store.create_chat("test-user", "ov-chat")
        store.set_override("test-user", "ov-chat", "chat", {"model": "ollama:qwen3"})

        await client.post(
            "/query",
            json={"query": "hello", "chat_id": "ov-chat", "user_id": "test-user"},
        )
        app.state.graph.run_graph_invoke.assert_called_once_with(
            "hello",
            "user_test-user:chat_ov-chat",
            configurable={"chat_name": "Ov Chat", "chat_id": "ov-chat"},
            extra_state=None,
            context={"model_overrides": {"chat": {"model": "ollama:qwen3"}}},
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
            configurable={"chat_name": "C Ctx", "chat_id": "c-ctx"},
            extra_state=None,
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
        )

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

    async def test_query_without_options_keeps_existing_behaviour(self, client, app):
        """A request that sends no options is still accepted unchanged."""
        response = await client.post(
            "/query",
            json={"query": "hello", "chat_id": "c-no-options", "user_id": "u"},
        )
        assert response.status_code == 200
        assert response.json() == {"result": "mock answer"}
        app.state.graph.run_graph_invoke.assert_awaited_once_with(
            "hello",
            "user_u:chat_c-no-options",
            configurable={"chat_name": "C No Options", "chat_id": "c-no-options"},
            extra_state=None,
            context={"model_overrides": {}},
        )

    async def test_query_empty_options_behaves_as_absent(self, client, app):
        """An empty ``options`` mapping is accepted and behaves as absent."""
        response = await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-empty-options",
                "user_id": "u",
                "options": {},
            },
        )
        assert response.status_code == 200
        assert response.json() == {"result": "mock answer"}
        app.state.graph.run_graph_invoke.assert_awaited_once_with(
            "hello",
            "user_u:chat_c-empty-options",
            configurable={"chat_name": "C Empty Options", "chat_id": "c-empty-options"},
            extra_state=None,
            context={"model_overrides": {}},
        )

    async def test_query_rejects_any_supplied_option_key(self, client):
        """RAG declares no options, so any key is rejected naming the key."""
        response = await client.post(
            "/query",
            json={
                "query": "hello",
                "chat_id": "c-unknown-option",
                "user_id": "u",
                "options": {"mode": "general"},
            },
        )
        assert response.status_code == 422
        body = response.json()
        assert "mode" in str(body)
        # The validation failure is attached to the ``options`` field.
        assert body["detail"][0]["loc"] == ["body", "options"]

    async def test_query_stream_rejects_supplied_option_key(self, client):
        """POST /query/stream also rejects any supplied option key."""
        response = await client.post(
            "/query/stream",
            json={
                "query": "hello",
                "chat_id": "c-unknown-option-stream",
                "user_id": "u",
                "options": {"temperature": 0.5},
            },
        )
        assert response.status_code == 422
        assert "temperature" in str(response.json())

    async def test_query_stream_without_options_still_streams(self, client):
        """A stream request with no options still emits the complete event."""
        async with client.stream(
            "POST",
            "/query/stream",
            json={"query": "hello", "chat_id": "c-stream-no-options", "user_id": "u"},
        ) as response:
            assert response.status_code == 200
            lines = []
            async for line in response.aiter_lines():
                lines.append(line)

        events = [json.loads(f[6:]) for f in lines if f.startswith("data: ")]
        assert events[-1] == {"type": "complete", "message_for_user": "mock answer"}
