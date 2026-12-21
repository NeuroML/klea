#!/usr/bin/env python3
"""
Tests for the generic shared API routers (health and models).

File: tests/test_api_routers.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from types import SimpleNamespace
from typing import ClassVar
from unittest import mock

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport

# https://www.python-httpx.org/advanced/transports/#asgi-transport
# Talk to FastAPI in-process without a real server.
# httpx.AsyncClient is needed over TestClient so
# streaming responses can be consumed via
# ``client.stream()`` + ``aiter_lines()``.
from klea_utils.api.chat_common import thread_id_for
from klea_utils.api.credentials import (
    create_credentials_router,
    credential_status,
    mask_secret,
)
from klea_utils.api.health import create_health_router
from klea_utils.api.models import create_models_router
from klea_utils.api.sessions import ChatPresenceRegistry, create_sessions_router
from klea_utils.api.sessions_db import SessionStore
from klea_utils.llm import LLMModel
from klea_utils.models_catalog import ModelCapabilities


@pytest.fixture
def app(tmp_path):
    """Create a minimal FastAPI app with health router and real SessionStore."""
    _app = FastAPI()
    _app.state.is_ready = True
    _app.state.chat_sessions = SessionStore(str(tmp_path / "sessions.db"))
    _app.include_router(create_health_router())
    yield _app
    _app.state.chat_sessions.close()


@pytest.fixture
async def client(app):
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as _client:
        yield _client


class TestHealth:
    """Health endpoint tests."""

    def setup_method(self):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    async def test_liveness(self, client):
        self.logger.info("Checking /health/live returns alive")
        response = await client.get("/health/live")
        self.logger.info(f"Status: {response.status_code}, body: {response.json()}")
        assert response.status_code == 200
        assert response.json() == {"status": "alive"}

    async def test_readiness_ready(self, client):
        self.logger.info("Checking /health/ready returns ready when is_ready=True")
        response = await client.get("/health/ready")
        self.logger.info(f"Status: {response.status_code}, body: {response.json()}")
        assert response.status_code == 200
        assert response.json() == {"status": "ready"}

    async def test_readiness_not_ready(self, app, client):
        self.logger.info("Checking /health/ready returns 503 when is_ready=False")
        app.state.is_ready = False
        self.logger.debug("Set app.state.is_ready = False")
        response = await client.get("/health/ready")
        self.logger.info(f"Status: {response.status_code}, body: {response.text!r}")
        assert response.status_code == 503
        assert response.text == "Service not ready"


class _FakeCheckpointer:
    """A minimal checkpointer recording thread deletions."""

    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        """Record one thread deletion."""
        self.deleted.append(thread_id)


@pytest.fixture
def fake_clock(monkeypatch):
    """Replace ``time.monotonic`` in the sessions module with a settable clock."""
    clock = {"now": 1000.0}

    class _Time:
        @staticmethod
        def monotonic() -> float:
            return clock["now"]

    monkeypatch.setattr("klea_utils.api.sessions.time", _Time)
    return clock


async def _create_chat(client, user_id: str = "u1", chat_id: str = "c1") -> None:
    """Create one chat through the router."""
    response = await client.post(f"/chat/{user_id}", json={"chat_id": chat_id})
    assert response.status_code == 200


class TestChatPresenceRegistry:
    """Unit tests for :class:`ChatPresenceRegistry`."""

    def test_touch_marks_thread_open_for_other_clients(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        assert registry.is_open_elsewhere("u:c") is False

        registry.touch("u:c", "client-a")

        assert registry.is_open_elsewhere("u:c", "client-b") is True
        assert registry.is_open_elsewhere("u:c", "client-a") is False
        assert registry.is_open_elsewhere("u:c") is True

    def test_touch_moves_client_off_its_previous_thread(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:a", "client-a")

        registry.touch("u:b", "client-a")

        assert registry.is_open_elsewhere("u:a", "client-b") is False
        assert registry.is_open_elsewhere("u:b", "client-b") is True

    def test_release_and_release_client(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:c", "client-a")
        registry.touch("u:c", "client-b")

        registry.release("u:c", "client-a")
        assert registry.is_open_elsewhere("u:c", "client-b") is False
        assert registry.is_open_elsewhere("u:c", "client-a") is True

        registry.release_client("client-b")
        assert registry.is_open_elsewhere("u:c", "client-a") is False
        assert registry.is_open_elsewhere("u:c") is False

    def test_clear_thread_and_clear_threads(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:a", "client-a")
        registry.touch("u:b", "client-b")

        registry.clear_thread("u:a")
        assert registry.is_open_elsewhere("u:a") is False
        assert registry.is_open_elsewhere("u:b") is True

        registry.clear_threads(["u:b", "missing-thread"])
        assert registry.is_open_elsewhere("u:b") is False

    def test_empty_client_id_is_ignored(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:c", "")
        assert registry.is_open_elsewhere("u:c") is False

        registry.touch("u:c", "client-a")
        registry.release("u:c", "")
        registry.release_client("")
        assert registry.is_open_elsewhere("u:c", "client-b") is True

    def test_ttl_expiry(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:c", "client-a")

        fake_clock["now"] += 29.0
        assert registry.is_open_elsewhere("u:c", "client-b") is True

        fake_clock["now"] += 2.0
        assert registry.is_open_elsewhere("u:c", "client-b") is False
        assert registry.is_open_elsewhere("u:c") is False

    def test_touch_refreshes_the_ttl(self, fake_clock):
        registry = ChatPresenceRegistry(ttl=30.0)
        registry.touch("u:c", "client-a")

        fake_clock["now"] += 20.0
        registry.touch("u:c", "client-a")
        fake_clock["now"] += 20.0
        assert registry.is_open_elsewhere("u:c", "client-b") is True

        fake_clock["now"] += 11.0
        assert registry.is_open_elsewhere("u:c", "client-b") is False


class TestPresenceEndpoints:
    """Presence registration/listing/release over the chat routes."""

    async def test_register_presence_and_list_flags(self, sessions_client):
        await _create_chat(sessions_client, "u1", "c1")
        response = await sessions_client.put(
            "/chat/u1/presence",
            json={"chat_id": "c1"},
            headers={"X-Klea-Client-Id": "client-a"},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

        owner_rows = (
            await sessions_client.get(
                "/chat/u1", headers={"X-Klea-Client-Id": "client-a"}
            )
        ).json()
        owner_row = next(row for row in owner_rows if row["chat_id"] == "c1")
        assert owner_row["open_elsewhere"] is False

        other_rows = (
            await sessions_client.get(
                "/chat/u1", headers={"X-Klea-Client-Id": "client-b"}
            )
        ).json()
        other_row = next(row for row in other_rows if row["chat_id"] == "c1")
        assert other_row["open_elsewhere"] is True

        # An anonymous caller treats any holder as elsewhere.
        anonymous_rows = (await sessions_client.get("/chat/u1")).json()
        anonymous_row = next(row for row in anonymous_rows if row["chat_id"] == "c1")
        assert anonymous_row["open_elsewhere"] is True

    async def test_release_presence_clears_open_elsewhere(self, sessions_client):
        await _create_chat(sessions_client, "u1", "c1")
        await sessions_client.put(
            "/chat/u1/presence",
            json={"chat_id": "c1"},
            headers={"X-Klea-Client-Id": "client-a"},
        )

        response = await sessions_client.delete(
            "/chat/u1/presence", headers={"X-Klea-Client-Id": "client-a"}
        )
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}

        rows = (
            await sessions_client.get(
                "/chat/u1", headers={"X-Klea-Client-Id": "client-b"}
            )
        ).json()
        row = next(row for row in rows if row["chat_id"] == "c1")
        assert row["open_elsewhere"] is False

    async def test_delete_refused_while_open_in_another_session(
        self, sessions_app, sessions_client
    ):
        store: SessionStore = sessions_app.state.chat_sessions
        store.create_chat("u1", "c1", "Chat")
        checkpointer = _FakeCheckpointer()
        sessions_app.state.graph = SimpleNamespace(checkpointer=checkpointer)
        await sessions_client.put(
            "/chat/u1/presence",
            json={"chat_id": "c1"},
            headers={"X-Klea-Client-Id": "client-a"},
        )

        response = await sessions_client.delete(
            "/chat/u1/c1", headers={"X-Klea-Client-Id": "client-b"}
        )
        assert response.status_code == 409
        assert "open in another session" in response.json()["detail"]

        # An anonymous caller is also refused.
        anonymous = await sessions_client.delete("/chat/u1/c1")
        assert anonymous.status_code == 409

        assert store.get_chat("u1", "c1") is not None
        assert checkpointer.deleted == []

    async def test_delete_allowed_for_the_owning_client(
        self, sessions_app, sessions_client
    ):
        store: SessionStore = sessions_app.state.chat_sessions
        store.create_chat("u1", "c1", "Chat")
        sessions_app.state.graph = SimpleNamespace(checkpointer=None)
        await sessions_client.put(
            "/chat/u1/presence",
            json={"chat_id": "c1"},
            headers={"X-Klea-Client-Id": "client-a"},
        )

        response = await sessions_client.delete(
            "/chat/u1/c1", headers={"X-Klea-Client-Id": "client-a"}
        )
        assert response.status_code == 200
        assert response.json() == {"status": "ok", "chat_id": "c1"}
        assert await store.aget_chat("u1", "c1") is None

    async def test_delete_active_run_refusal_unchanged(
        self, sessions_app, sessions_client, monkeypatch
    ):
        store: SessionStore = sessions_app.state.chat_sessions
        store.create_chat("u1", "c1", "Chat")

        class _ActiveRegistry:
            def is_active(self, thread_id: str) -> bool:
                return thread_id == thread_id_for("u1", "c1")

        monkeypatch.setattr(
            "klea_utils.api.sessions._active_runs",
            lambda request: _ActiveRegistry(),
        )
        response = await sessions_client.delete("/chat/u1/c1")
        assert response.status_code == 409
        assert (
            response.json()["detail"]
            == "Chat has an active run; stop it before deleting."
        )
        assert store.get_chat("u1", "c1") is not None

    async def test_delete_user_clears_presence(self, sessions_app, sessions_client):
        store: SessionStore = sessions_app.state.chat_sessions
        store.create_chat("u1", "c1", "Chat")
        sessions_app.state.graph = SimpleNamespace(checkpointer=None)
        await sessions_client.put(
            "/chat/u1/presence",
            json={"chat_id": "c1"},
            headers={"X-Klea-Client-Id": "client-a"},
        )

        response = await sessions_client.delete("/chat/u1")
        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "user_id": "u1",
            "removed": 1,
        }

        # Recreate the same chat id: the deleted thread's presence is gone.
        store.create_chat("u1", "c1", "Again")
        rows = (
            await sessions_client.get(
                "/chat/u1", headers={"X-Klea-Client-Id": "client-b"}
            )
        ).json()
        row = next(row for row in rows if row["chat_id"] == "c1")
        assert row["open_elsewhere"] is False
        assert row["active"] is False


@pytest.fixture
def models_app(tmp_path):
    """FastAPI app with a graph exposing ``llm_models`` with required flags."""
    _app = FastAPI()
    _app.state.is_ready = True
    _app.state.chat_sessions = SessionStore(str(tmp_path / "models.db"))

    class _Graph:
        llm_models: ClassVar[dict[str, LLMModel]] = {
            "chat": LLMModel(instance=None, model_name="ollama:qwen3:0.6b"),
            "guard": LLMModel(
                instance=None, model_name="", required=False, modifiable=False
            ),
            "plan": LLMModel(instance=None, model_name="", required=True),
            "embedding": LLMModel(
                instance=None, model_name="ollama:bge-m3", model_type="embedding"
            ),
        }

    _app.state.graph = _Graph()
    _app.include_router(create_models_router())
    yield _app
    _app.state.chat_sessions.close()


@pytest.fixture
async def models_client(models_app):
    transport = ASGITransport(app=models_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as _client:
        yield _client


class TestModels:
    """Models endpoint tests (active model config)."""

    def setup_method(self):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    async def test_active_models_includes_required_flag(self, models_client):
        """GET /models/active reports required and modifiable per role."""
        response = await models_client.get(
            "/chat/u1/c1/models/active",
        )
        assert response.status_code == 200
        data = response.json()
        assert data["chat"]["required"] is True
        assert data["chat"]["modifiable"] is True
        assert data["chat"]["model"] == "ollama:qwen3:0.6b"
        assert data["chat"]["model_type"] == "text_generation"
        assert data["embedding"]["model_type"] == "embedding"
        # Guard is optional and locked; plan is required but not set.
        assert data["guard"]["required"] is False
        assert data["guard"]["modifiable"] is False
        assert data["plan"]["required"] is True
        assert data["plan"]["model"] == ""

    async def test_user_defaults_active(self, models_client):
        """Per-session defaults are returned with overridden=True for that scope."""
        response = await models_client.post(
            "/chat/u1/models/overrides/plan", json={"model": "ollama:qwen3"}
        )
        assert response.status_code == 200
        data = (await models_client.get("/chat/u1/models/active")).json()
        assert data["plan"]["model"] == "ollama:qwen3"
        assert data["plan"]["overridden"] is True
        assert data["chat"]["overridden"] is False
        assert "session_overridden" not in data["plan"]

    async def test_chat_active_inherits_user_default(self, models_client):
        """A chat inherits the session default and flags it as session_overridden."""
        await models_client.post(
            "/chat/u1/models/overrides/plan", json={"model": "ollama:qwen3"}
        )
        data = (await models_client.get("/chat/u1/c1/models/active")).json()
        assert data["plan"]["model"] == "ollama:qwen3"
        assert data["plan"]["overridden"] is False
        assert data["plan"]["session_overridden"] is True

    async def test_chat_override_wins_and_promotes(self, models_client):
        """A chat override beats the session default and updates it by default."""
        await models_client.post(
            "/chat/u1/models/overrides/plan", json={"model": "ollama:qwen3"}
        )
        response = await models_client.post(
            "/chat/u1/c1/models/overrides/plan", json={"model": "openai:gpt-4o"}
        )
        assert response.status_code == 200
        assert response.json()["promoted"] is True

        chat = (await models_client.get("/chat/u1/c1/models/active")).json()
        assert chat["plan"]["model"] == "openai:gpt-4o"
        assert chat["plan"]["overridden"] is True
        assert chat["plan"]["session_overridden"] is True

        user = (await models_client.get("/chat/u1/models/active")).json()
        assert user["plan"]["model"] == "openai:gpt-4o"

    async def test_chat_override_promote_disabled(self, models_client):
        """promote_default=False keeps the session default unchanged."""
        await models_client.post(
            "/chat/u1/c1/models/overrides/chat",
            json={"model": "openai:gpt-4o", "promote_default": False},
        )
        user = (await models_client.get("/chat/u1/models/active")).json()
        assert user["chat"]["model"] == "ollama:qwen3:0.6b"

    async def test_new_chat_inherits_but_saved_chat_keeps_its_models(
        self, models_client
    ):
        """A new chat starts from the default; a saved chat keeps its choice.

        This is the intended "latest chat is the default" behaviour: chat A's
        save becomes the session default that a *new* chat B inherits, but B's
        own save must not change A back or forward.
        """
        await models_client.post(
            "/chat/u1/chat-a/models/overrides/chat", json={"model": "openai:a"}
        )
        inherited = (await models_client.get("/chat/u1/chat-b/models/active")).json()
        assert inherited["chat"]["model"] == "openai:a"
        assert inherited["chat"]["overridden"] is False
        assert inherited["chat"]["session_overridden"] is True

        await models_client.post(
            "/chat/u1/chat-b/models/overrides/chat", json={"model": "openai:b"}
        )
        own_a = (await models_client.get("/chat/u1/chat-a/models/active")).json()
        own_b = (await models_client.get("/chat/u1/chat-b/models/active")).json()
        assert own_a["chat"]["model"] == "openai:a"
        assert own_b["chat"]["model"] == "openai:b"
        # ... and the latest save is only the default for chats without a
        # selection of their own.
        user = (await models_client.get("/chat/u1/models/active")).json()
        assert user["chat"]["model"] == "openai:b"

    async def test_clear_chat_override_falls_back_to_default(self, models_client):
        """Clearing a chat override reverts to the session default."""
        await models_client.post(
            "/chat/u1/models/overrides/plan", json={"model": "ollama:qwen3"}
        )
        await models_client.post(
            "/chat/u1/c1/models/overrides/plan",
            json={"model": "openai:gpt-4o", "promote_default": False},
        )
        await models_client.delete("/chat/u1/c1/models/overrides/plan")
        data = (await models_client.get("/chat/u1/c1/models/active")).json()
        assert data["plan"]["model"] == "ollama:qwen3"
        assert data["plan"]["overridden"] is False

    async def test_active_includes_credential_status(
        self, models_app, models_client, monkeypatch
    ):
        """The active config reports how each role's credential is supplied."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        models_app.state.chat_sessions.set_credential("u1", "openai", "", "sk-1234")
        await models_client.post(
            "/chat/u1/models/overrides/chat", json={"model": "openai:gpt-4o"}
        )
        data = (await models_client.get("/chat/u1/models/active")).json()
        assert data["chat"]["credential"]["source"] == "user"
        assert data["chat"]["credential"]["masked"] == "...1234"
        # A fresh user with the default Ollama chat role needs no key.
        default = (await models_client.get("/chat/u2/models/active")).json()
        assert default["chat"]["credential"]["requires_key"] is False
        assert default["chat"]["credential"]["source"] == "none"

    async def test_locked_role_rejected(self, models_client):
        """A non-modifiable role cannot be set at either scope."""
        user = await models_client.post(
            "/chat/u1/models/overrides/guard", json={"model": "x"}
        )
        assert user.status_code == 403
        chat = await models_client.post(
            "/chat/u1/c1/models/overrides/guard", json={"model": "x"}
        )
        assert chat.status_code == 403

    async def test_post_ignores_legacy_api_key(self, models_app, models_client):
        """A legacy api_key in the body is not persisted in the override."""
        await models_client.post(
            "/chat/u1/c1/models/overrides/chat",
            json={"model": "openai:gpt-4o", "api_key": "sk-secret"},
        )
        overrides = models_app.state.chat_sessions.get_overrides("u1", "c1")
        assert overrides["chat"] == {"model": "openai:gpt-4o"}

    async def test_overrides_get_masks_api_key(self, models_app, models_client):
        """GET /models/overrides masks any legacy plaintext api_key."""
        store: SessionStore = models_app.state.chat_sessions
        store.create_chat("u1", "c1")
        store.set_override(
            "u1",
            "c1",
            "chat",
            {"model": "openai:gpt-4o", "api_key": "sk-secret-1234"},
        )
        response = await models_client.get("/chat/u1/c1/models/overrides")
        assert response.status_code == 200
        assert "sk-secret-1234" not in response.text
        assert response.json()["chat"]["api_key"] == "...1234"

    async def test_catalogue_providers(self, models_client):
        """GET /models/catalogue without a provider lists the providers."""
        with mock.patch(
            "klea_utils.api.models.list_catalog_providers",
            return_value=["custom", "ollama", "openai"],
        ):
            response = await models_client.get("/chat/u1/models/catalogue")
        self.logger.info(f"Status: {response.status_code}, body: {response.json()}")
        assert response.status_code == 200
        assert response.json() == {"providers": ["custom", "ollama", "openai"]}

    async def test_catalogue_models_for_provider(self, models_client):
        """GET /models/catalogue?provider= lists that provider's models."""
        with (
            mock.patch(
                "klea_utils.api.models.list_catalog_models",
                return_value=["gpt-4o", "gpt-4o-mini"],
            ) as list_models,
            mock.patch(
                "klea_utils.api.models.get_catalog_model_capabilities",
                return_value=None,
            ),
        ):
            response = await models_client.get(
                "/chat/u1/models/catalogue", params={"provider": "openai"}
            )
        assert response.status_code == 200
        assert response.json() == {
            "provider": "openai",
            "models": ["gpt-4o", "gpt-4o-mini"],
            "capabilities": {},
        }
        list_models.assert_called_once_with("openai")

    async def test_catalogue_does_not_shadow_session_routes(self, models_client):
        """The catalogue route sits next to the session routes without clashing."""
        response = await models_client.get("/chat/u1/models/active")
        assert response.status_code == 200
        assert "chat" in response.json()

    async def test_catalogue_models_include_capabilities(self, models_client):
        """The provider branch carries per-model capabilities; misses are omitted."""
        resolved = ModelCapabilities(
            temperature=False,
            reasoning=True,
            reasoning_options=[{"type": "effort", "values": ["low", "high"]}],
            structured_output=True,
            tool_call=True,
            attachment=True,
            status="stable",
        )

        def _capabilities(provider, model):
            return resolved if model == "gpt-4o" else None

        with (
            mock.patch(
                "klea_utils.api.models.list_catalog_models",
                return_value=["gpt-4o", "gpt-4o-mini"],
            ),
            mock.patch(
                "klea_utils.api.models.get_catalog_model_capabilities",
                side_effect=_capabilities,
            ) as get_capabilities,
        ):
            response = await models_client.get(
                "/chat/u1/models/catalogue", params={"provider": "openai"}
            )
        self.logger.info(f"Status: {response.status_code}, body: {response.json()}")
        assert response.status_code == 200
        body = response.json()
        assert body["provider"] == "openai"
        assert body["models"] == ["gpt-4o", "gpt-4o-mini"]
        assert list(body["capabilities"]) == ["gpt-4o"]
        assert body["capabilities"]["gpt-4o"] == {
            "temperature": False,
            "reasoning": True,
            "reasoning_options": [{"type": "effort", "values": ["low", "high"]}],
            "structured_output": True,
            "tool_call": True,
            "attachment": True,
            "interleaved": None,
            "status": "stable",
        }
        assert get_capabilities.call_count == 2

    async def test_catalogue_capabilities_empty_when_nothing_resolves(
        self, models_client
    ):
        """Uncatalogued models are omitted, leaving an empty capabilities mapping."""
        with (
            mock.patch(
                "klea_utils.api.models.list_catalog_models",
                return_value=["llama3:latest"],
            ),
            mock.patch(
                "klea_utils.api.models.get_catalog_model_capabilities",
                return_value=None,
            ),
        ):
            response = await models_client.get(
                "/chat/u1/models/catalogue", params={"provider": "ollama"}
            )
        assert response.status_code == 200
        assert response.json() == {
            "provider": "ollama",
            "models": ["llama3:latest"],
            "capabilities": {},
        }

    async def test_unknown_role_rejected_session_scope(self, models_app, models_client):
        """POST to an undeclared role at session scope is rejected and not stored."""
        response = await models_client.post(
            "/chat/u1/models/overrides/mystery", json={"model": "ollama:qwen3"}
        )
        assert response.status_code == 422
        detail = response.json()["detail"]
        assert "mystery" in detail
        assert "plan" in detail
        assert models_app.state.chat_sessions.get_session_overrides("u1") == {}

    async def test_unknown_role_rejected_chat_scope(self, models_app, models_client):
        """POST to an undeclared role at chat scope is rejected and not stored."""
        response = await models_client.post(
            "/chat/u1/c1/models/overrides/mystery", json={"model": "ollama:qwen3"}
        )
        assert response.status_code == 422
        assert "mystery" in response.json()["detail"]
        assert models_app.state.chat_sessions.get_overrides("u1", "c1") == {}

    async def test_unknown_role_delete_rejected_unless_stored(
        self, models_app, models_client
    ):
        """DELETE of an unknown role is 422, unless a stored override exists."""
        response = await models_client.delete("/chat/u1/c1/models/overrides/mystery")
        assert response.status_code == 422

        store: SessionStore = models_app.state.chat_sessions
        store.create_chat("u1", "c1")
        store.set_override("u1", "c1", "mystery", {"model": "x"})
        response = await models_client.delete("/chat/u1/c1/models/overrides/mystery")
        assert response.status_code == 200
        assert "mystery" not in store.get_overrides("u1", "c1")

    async def test_known_role_still_accepted(self, models_client):
        """A declared role is still accepted (the rejection is role-specific)."""
        response = await models_client.post(
            "/chat/u1/models/overrides/chat", json={"model": "openai:gpt-4o"}
        )
        assert response.status_code == 200

    async def test_chat_override_round_trips_effort_variant(
        self, models_app, models_client
    ):
        """A ``#high`` effort variant survives the chat-scope override round-trip."""
        response = await models_client.post(
            "/chat/u1/c1/models/overrides/chat",
            json={"model": "openai:gpt-5.6-sol#high"},
        )
        assert response.status_code == 200
        store: SessionStore = models_app.state.chat_sessions
        assert store.get_overrides("u1", "c1")["chat"] == {
            "model": "openai:gpt-5.6-sol#high"
        }
        data = (await models_client.get("/chat/u1/c1/models/active")).json()
        assert data["chat"]["model"] == "openai:gpt-5.6-sol#high"

    async def test_session_override_round_trips_effort_variant(
        self, models_app, models_client
    ):
        """A ``#high`` effort variant survives the session-scope override round-trip."""
        response = await models_client.post(
            "/chat/u1/models/overrides/chat",
            json={"model": "openai:gpt-5.6-sol#high"},
        )
        assert response.status_code == 200
        store: SessionStore = models_app.state.chat_sessions
        assert store.get_session_overrides("u1")["chat"] == {
            "model": "openai:gpt-5.6-sol#high"
        }
        data = (await models_client.get("/chat/u1/models/active")).json()
        assert data["chat"]["model"] == "openai:gpt-5.6-sol#high"

    async def test_override_round_trips_without_effort_variant(
        self, models_app, models_client
    ):
        """A model with no effort variant round-trips with no trailing ``#``."""
        await models_client.post(
            "/chat/u1/c1/models/overrides/chat",
            json={"model": "openai:gpt-5.6-sol"},
        )
        store: SessionStore = models_app.state.chat_sessions
        assert store.get_overrides("u1", "c1")["chat"] == {
            "model": "openai:gpt-5.6-sol"
        }
        data = (await models_client.get("/chat/u1/c1/models/active")).json()
        assert data["chat"]["model"] == "openai:gpt-5.6-sol"
        assert not data["chat"]["model"].endswith("#")

    async def test_chat_override_promotes_effort_variant_to_default(
        self, models_app, models_client
    ):
        """promote_default writes the full ``#high`` string into the default."""
        await models_client.post(
            "/chat/u1/c1/models/overrides/chat",
            json={"model": "openai:gpt-5.6-sol#high", "promote_default": True},
        )
        store: SessionStore = models_app.state.chat_sessions
        assert store.get_session_overrides("u1")["chat"] == {
            "model": "openai:gpt-5.6-sol#high"
        }
        user = (await models_client.get("/chat/u1/models/active")).json()
        assert user["chat"]["model"] == "openai:gpt-5.6-sol#high"

    async def test_active_omits_stale_stored_role(self, models_app, models_client):
        """A stored override for an undeclared role is not surfaced as active."""
        models_app.state.chat_sessions.set_session_override(
            "u1", "mystery", {"model": "x"}
        )
        data = (await models_client.get("/chat/u1/models/active")).json()
        assert "mystery" not in data


def test_mask_secret():
    """mask_secret exposes only the last four characters."""
    assert mask_secret("sk-secret-1234") == "...1234"
    assert mask_secret("") == ""
    assert mask_secret(None) == ""


@pytest.fixture
def credentials_app(tmp_path):
    """FastAPI app exposing the credentials router over a real store."""
    _app = FastAPI()
    _app.state.is_ready = True
    _app.state.chat_sessions = SessionStore(str(tmp_path / "creds.db"))
    _app.include_router(create_credentials_router())
    yield _app
    _app.state.chat_sessions.close()


@pytest.fixture
async def credentials_client(credentials_app):
    transport = ASGITransport(app=credentials_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as _client:
        yield _client


class TestCredentials:
    """Credentials endpoint tests (per-user provider credentials)."""

    def setup_method(self):
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    async def test_list_empty(self, credentials_client):
        """A user with no stored credentials lists nothing."""
        response = await credentials_client.get("/credentials/u1")
        assert response.status_code == 200
        assert response.json() == []

    async def test_put_then_list_masked(self, credentials_client):
        """A stored credential is listed masked, never raw."""
        response = await credentials_client.put(
            "/credentials/u1",
            json={"provider": "OpenAI", "secret": "sk-secret-1234"},
        )
        assert response.status_code == 200
        assert response.json()["provider"] == "openai"

        response = await credentials_client.get("/credentials/u1")
        assert response.status_code == 200
        assert "sk-secret-1234" not in response.text
        items = response.json()
        assert len(items) == 1
        assert items[0]["provider"] == "openai"
        assert items[0]["source"] == "user"
        assert items[0]["masked"] == "...1234"

    async def test_put_rejects_empty_fields(self, credentials_client):
        """Empty provider/secret are rejected."""
        r1 = await credentials_client.put(
            "/credentials/u1", json={"provider": "  ", "secret": "sk"}
        )
        assert r1.status_code == 422
        r2 = await credentials_client.put(
            "/credentials/u1", json={"provider": "openai", "secret": "   "}
        )
        assert r2.status_code == 422

    async def test_delete_credential(self, credentials_client):
        """DELETE removes the provider's credential."""
        await credentials_client.put(
            "/credentials/u1", json={"provider": "openai", "secret": "sk"}
        )
        response = await credentials_client.delete("/credentials/u1/openai")
        assert response.status_code == 200
        assert (await credentials_client.get("/credentials/u1")).json() == []

    async def test_endpoint_scoped_credentials(self, credentials_client):
        """Custom endpoints under one provider are distinct scopes."""
        await credentials_client.put(
            "/credentials/u1",
            json={"provider": "custom", "endpoint": "https://a/v1", "secret": "sk-a"},
        )
        await credentials_client.put(
            "/credentials/u1",
            json={"provider": "custom", "endpoint": "https://b/v1", "secret": "sk-b"},
        )
        items = (await credentials_client.get("/credentials/u1")).json()
        scopes = {(i["provider"], i["endpoint"]) for i in items}
        assert scopes == {
            ("custom", "https://a/v1"),
            ("custom", "https://b/v1"),
        }

    def test_credential_status_user(self, credentials_app):
        """A stored credential reports source=user with a masked value."""
        store: SessionStore = credentials_app.state.chat_sessions
        store.set_credential("u1", "openai", "", "sk-secret-1234")
        status = credential_status(store, "u1", "openai:gpt-4o")
        assert status["source"] == "user"
        assert status["requires_key"] is True
        assert status["masked"] == "...1234"

    def test_credential_status_env(self, credentials_app, monkeypatch):
        """With no stored credential, a set env var reports source=env."""
        monkeypatch.setenv("OPENAI_API_KEY", "sk-env-9999")
        status = credential_status(
            credentials_app.state.chat_sessions, "u1", "openai:gpt-4o"
        )
        assert status["source"] == "env"
        assert status["masked"] == "...9999"

    def test_credential_status_none(self, credentials_app, monkeypatch):
        """With neither stored nor env, source=none."""
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        status = credential_status(
            credentials_app.state.chat_sessions, "u1", "openai:gpt-4o"
        )
        assert status["source"] == "none"
        assert status["masked"] == ""

    def test_credential_status_local_provider(self, credentials_app):
        """A local provider needs no key and is not 'missing'."""
        status = credential_status(
            credentials_app.state.chat_sessions, "u1", "ollama:qwen3"
        )
        assert status["requires_key"] is False
        assert status["source"] == "none"

    def test_credential_status_local_huggingface_is_keyless(self, credentials_app):
        """A local HuggingFace backend needs no key, unlike the hosted one."""
        store: SessionStore = credentials_app.state.chat_sessions
        local = credential_status(store, "u1", "huggingface:org/model:local")
        assert local["requires_key"] is False
        hosted = credential_status(store, "u1", "huggingface:org/model")
        assert hosted["requires_key"] is True

    def test_credential_status_huggingface_reads_hf_token(
        self, credentials_app, monkeypatch
    ):
        """The hosted HuggingFace backend reads HF_TOKEN, not HUGGINGFACE_API_KEY."""
        monkeypatch.setenv("HF_TOKEN", "hf-env-4321")
        monkeypatch.delenv("HUGGINGFACE_API_KEY", raising=False)
        status = credential_status(
            credentials_app.state.chat_sessions, "u1", "huggingface:org/model"
        )
        assert status["source"] == "env"
        assert status["masked"] == "...4321"


class _FakeCheckpointer:
    """Records ``adelete_thread`` calls (stands in for a LangGraph checkpointer)."""

    def __init__(self):
        self.deleted: list[str] = []

    async def adelete_thread(self, thread_id: str) -> None:
        self.deleted.append(thread_id)


class _FakeGraph:
    """Minimal graph bundle: only ``checkpointer`` is used by the routes."""

    def __init__(self):
        self.checkpointer = _FakeCheckpointer()


@pytest.fixture
def sessions_app(tmp_path):
    """A FastAPI app exposing the sessions router over a real SessionStore."""

    _app = FastAPI()
    _app.state.chat_sessions = SessionStore(str(tmp_path / "sessions.db"))
    _app.state.graph = _FakeGraph()
    _app.include_router(create_sessions_router())
    yield _app
    _app.state.chat_sessions.close()


@pytest.fixture
async def sessions_client(sessions_app):
    transport = ASGITransport(app=sessions_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test"
    ) as _client:
        yield _client


class TestSessionsDelete:
    """Per-chat and per-user delete also purge the LangGraph checkpoint history."""

    async def test_delete_chat_purges_checkpoint(self, sessions_app, sessions_client):
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        response = await sessions_client.delete("/chat/u1/c1")

        assert response.status_code == 200
        assert sessions_app.state.graph.checkpointer.deleted == ["user_u1:chat_c1"]
        assert (await sessions_client.get("/chat/u1")).json() == []

    async def test_delete_missing_chat_is_404(self, sessions_app, sessions_client):
        response = await sessions_client.delete("/chat/u1/nope")
        assert response.status_code == 404

    async def test_list_chats_reports_active_flag(self, sessions_app, sessions_client):
        import asyncio

        from klea_utils.api.runs import ActiveRunRegistry

        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        await sessions_client.post("/chat/u1", json={"chat_id": "c2"})
        registry = getattr(sessions_app.state, "active_runs", None)
        if registry is None:
            registry = ActiveRunRegistry()
            sessions_app.state.active_runs = registry
        task = asyncio.create_task(asyncio.sleep(60))
        registry.register("user_u1:chat_c1", task)
        try:
            chats = (await sessions_client.get("/chat/u1")).json()
        finally:
            task.cancel()
        by_id = {chat["chat_id"]: chat for chat in chats}
        assert by_id["c1"]["active"] is True
        assert by_id["c2"]["active"] is False

    async def test_delete_active_chat_is_409_and_preserves_state(
        self, sessions_app, sessions_client
    ):
        import asyncio

        from klea_utils.api.runs import ActiveRunRegistry

        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        registry = getattr(sessions_app.state, "active_runs", None)
        if registry is None:
            registry = ActiveRunRegistry()
            sessions_app.state.active_runs = registry
        task = asyncio.create_task(asyncio.sleep(60))
        registry.register("user_u1:chat_c1", task)
        try:
            response = await sessions_client.delete("/chat/u1/c1")
        finally:
            task.cancel()
        assert response.status_code == 409
        chats = (await sessions_client.get("/chat/u1")).json()
        assert [chat["chat_id"] for chat in chats] == ["c1"]
        assert sessions_app.state.graph.checkpointer.deleted == []

    async def test_delete_inactive_chat_still_succeeds(
        self, sessions_app, sessions_client
    ):
        """An inactive chat deletes exactly as before (no registry gate)."""
        import asyncio

        from klea_utils.api.runs import ActiveRunRegistry

        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        registry = getattr(sessions_app.state, "active_runs", None)
        if registry is None:
            registry = ActiveRunRegistry()
            sessions_app.state.active_runs = registry
        # A run that already finished leaves the thread inactive.
        task = asyncio.create_task(asyncio.sleep(0))
        registry.register("user_u1:chat_c1", task)
        await task
        listed = (await sessions_client.get("/chat/u1")).json()
        assert listed[0]["active"] is False
        response = await sessions_client.delete("/chat/u1/c1")
        assert response.status_code == 200
        assert (await sessions_client.get("/chat/u1")).json() == []
        assert sessions_app.state.graph.checkpointer.deleted == ["user_u1:chat_c1"]

    async def test_delete_user_purges_each_checkpoint(
        self, sessions_app, sessions_client
    ):
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        await sessions_client.post("/chat/u1", json={"chat_id": "c2"})

        response = await sessions_client.delete("/chat/u1")

        assert response.status_code == 200
        assert sorted(sessions_app.state.graph.checkpointer.deleted) == [
            "user_u1:chat_c1",
            "user_u1:chat_c2",
        ]
        assert (await sessions_client.get("/chat/u1")).json() == []

    async def test_delete_chat_vacuums_checkpointer(
        self, sessions_app, sessions_client, monkeypatch
    ):
        """Deleting a chat vacuums the checkpoint store after the thread purge."""
        calls: list[object] = []

        async def _record(checkpointer):
            calls.append(checkpointer)

        monkeypatch.setattr("klea_utils.api.sessions.vacuum_checkpointer", _record)
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})

        response = await sessions_client.delete("/chat/u1/c1")

        assert response.status_code == 200
        assert calls == [sessions_app.state.graph.checkpointer]

    async def test_delete_user_vacuums_checkpointer(
        self, sessions_app, sessions_client, monkeypatch
    ):
        """Deleting a user vacuums the checkpoint store once after the purges."""
        calls: list[object] = []

        async def _record(checkpointer):
            calls.append(checkpointer)

        monkeypatch.setattr("klea_utils.api.sessions.vacuum_checkpointer", _record)
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        await sessions_client.post("/chat/u1", json={"chat_id": "c2"})

        response = await sessions_client.delete("/chat/u1")

        assert response.status_code == 200
        assert calls == [sessions_app.state.graph.checkpointer]


class TestSessionsRename:
    """A rename that updates no rows is a 404, not a silent success."""

    async def test_rename_missing_chat_is_404(self, sessions_app, sessions_client):
        response = await sessions_client.patch("/chat/u1/nope", json={"title": "x"})
        assert response.status_code == 404

    async def test_zero_row_rename_is_404(
        self, sessions_app, sessions_client, monkeypatch
    ):
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})
        monkeypatch.setattr(
            sessions_app.state.chat_sessions, "rename_chat", lambda *a, **k: False
        )

        response = await sessions_client.patch("/chat/u1/c1", json={"title": "New"})

        assert response.status_code == 404

    async def test_rename_success_returns_new_title(
        self, sessions_app, sessions_client
    ):
        await sessions_client.post("/chat/u1", json={"chat_id": "c1"})

        response = await sessions_client.patch("/chat/u1/c1", json={"title": "New"})

        assert response.status_code == 200
        assert response.json()["title"] == "New"
