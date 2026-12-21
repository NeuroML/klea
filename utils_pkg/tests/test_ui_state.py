#!/usr/bin/env python3
"""
Tests for the NiceGUI frontend state helpers.

File: tests/test_ui_state.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from klea_utils.ui.state import (
    chat_indicator,
    format_token_usage,
    missing_credentials,
    resolve_chat_choice,
    resolve_choice,
)
from klea_utils.ui.web.nicegui.components.context import PageContext

OPTIONS = ("general", "scientific")


class _FakeTask:
    """Minimal asyncio.Task stand-in for the registry tests."""

    def __init__(self, done: bool) -> None:
        self._done = done

    def done(self) -> bool:
        """Return the configured done state."""
        return self._done


def test_chat_is_streaming_reads_the_registry():
    """Only a live task for this page's user_id:chat_id counts."""
    ctx = PageContext(server_url="http://x", user_id="u")

    assert ctx.chat_is_streaming("c") is False

    ctx.stream_tasks["u:c"] = _FakeTask(done=False)
    assert ctx.chat_is_streaming("c") is True

    ctx.stream_tasks["u:c"] = _FakeTask(done=True)
    assert ctx.chat_is_streaming("c") is False

    # Another chat's task does not make this chat look busy.
    ctx.stream_tasks["u:other"] = _FakeTask(done=False)
    assert ctx.chat_is_streaming("c") is False


def test_chat_indicator_states_and_precedence():
    """The avatar indicator shows running > awaiting > pinned > history."""
    # Streaming wins over everything, and is a spinner (not an icon).
    assert chat_indicator(streaming=True, awaiting=True, pinned=True, active=False) == (
        "spinner",
        "",
        "w-4 h-4",
    )
    assert chat_indicator(
        streaming=True, awaiting=False, pinned=False, active=True
    ) == ("spinner", "", "w-4 h-4 text-primary")

    # Awaiting input (amber) beats pinned.
    assert chat_indicator(
        streaming=False, awaiting=True, pinned=True, active=False
    ) == ("icon", "help_outline", "text-amber")

    # Pinned vs plain history.
    assert chat_indicator(
        streaming=False, awaiting=False, pinned=True, active=False
    ) == ("icon", "push_pin", "")
    assert chat_indicator(
        streaming=False, awaiting=False, pinned=False, active=False
    ) == ("icon", "history", "")

    # The active chat is coloured, whatever the base icon.
    assert chat_indicator(
        streaming=False, awaiting=False, pinned=False, active=True
    ) == ("icon", "history", "text-primary")

    # A run owned by another session gets its own distinct marker.
    assert chat_indicator(
        streaming=False,
        awaiting=False,
        pinned=False,
        active=False,
        active_elsewhere=True,
    ) == ("icon", "sync", "text-warning animate-spin")
    assert chat_indicator(
        streaming=False, awaiting=False, pinned=True, active=True
    ) == ("icon", "push_pin", "text-primary")


def test_pending_wins():
    """The pending (next-query) choice is used when valid."""
    assert resolve_choice("scientific", "general", "general", OPTIONS, "general") == (
        "scientific"
    )


def test_pref_used_without_pending():
    """The per-chat preference is used when there is no pending choice."""
    assert resolve_choice(None, "scientific", "general", OPTIONS, "general") == (
        "scientific"
    )


def test_context_used_without_pending_or_pref():
    """The hydrated context value is used last."""
    assert resolve_choice(None, None, "scientific", OPTIONS, "general") == "scientific"


def test_default_when_no_valid_choice():
    """An invalid candidate is skipped and the default returned."""
    assert resolve_choice(None, "bogus", None, OPTIONS, "general") == "general"
    assert resolve_choice(None, None, None, OPTIONS, "general") == "general"


def test_chat_choice_pending_before_chat_exists():
    """Before a chat exists the pending page-session choice is honored."""
    assert (
        resolve_chat_choice(None, "scientific", None, None, OPTIONS, "general")
        == "scientific"
    )


def test_chat_choice_per_chat_state_wins():
    """With a chat active, its own preference/context beat the stale pending."""
    chat = {"mode_pref": "scientific"}
    assert (
        resolve_chat_choice(chat, "general", "scientific", None, OPTIONS, "general")
        == "scientific"
    )


def test_chat_choice_context_when_no_pref():
    """With a chat active and no preference, its hydrated context is used."""
    chat = {"context": {}}
    assert (
        resolve_chat_choice(chat, "general", None, "scientific", OPTIONS, "general")
        == "scientific"
    )


def test_chat_choice_ignores_pending_for_existing_chat():
    """A stale pending from another chat cannot leak into an existing chat."""
    chat = {"context": {}}
    assert (
        resolve_chat_choice(chat, "scientific", None, None, OPTIONS, "general")
        == "general"
    )


def test_missing_credentials_flags_required_unset():
    """A required provider with source=none is reported (by role)."""
    info = {
        "chat": {
            "model": "openai:gpt-4o",
            "credential": {
                "provider": "openai",
                "requires_key": True,
                "source": "none",
            },
        }
    }
    assert missing_credentials(info) == ["chat"]


def test_missing_credentials_ignores_env_and_user():
    """Stored or environment credentials are not 'missing'."""
    info = {
        "chat": {
            "model": "openai:gpt-4o",
            "credential": {"provider": "openai", "requires_key": True, "source": "env"},
        },
        "plan": {
            "model": "anthropic:claude",
            "credential": {
                "provider": "anthropic",
                "requires_key": True,
                "source": "user",
            },
        },
    }
    assert missing_credentials(info) == []


def test_missing_credentials_ignores_keyless_provider():
    """A local (key-less) provider is never 'missing'."""
    info = {
        "chat": {
            "model": "ollama:qwen3",
            "credential": {
                "provider": "ollama",
                "requires_key": False,
                "source": "none",
            },
        }
    }
    assert missing_credentials(info) == []


def test_missing_credentials_ignores_unset_model():
    """A role with no resolved model is not flagged."""
    info = {
        "plan": {
            "model": "",
            "credential": {
                "provider": "openai",
                "requires_key": True,
                "source": "none",
            },
        }
    }
    assert missing_credentials(info) == []


def test_missing_credentials_without_credential_block():
    """A config without a credential block is treated as not missing."""
    assert missing_credentials({"chat": {"model": "openai:gpt-4o"}}) == []


def test_format_token_usage_without_cached_tokens():
    assert format_token_usage({"input_tokens": 10, "output_tokens": 5}) == (
        "10 in / 5 out"
    )


def test_format_token_usage_shows_cached_subset():
    assert (
        format_token_usage(
            {
                "input_tokens": 123456,
                "output_tokens": 7890,
                "cached_tokens": 1000,
            }
        )
        == "123,456 in (1,000 cached) / 7,890 out"
    )
    assert (
        format_token_usage({"input_tokens": 10, "output_tokens": 5, "cached_tokens": 0})
        == "10 in / 5 out"
    )


def test_format_token_usage_by_model_sorted_rows():
    """A two-model mapping renders sorted ``(model, line)`` rows."""
    from klea_utils.ui.state import format_token_usage, format_token_usage_by_model

    by_model = {
        "zeta-model": {
            "input_tokens": 10,
            "output_tokens": 5,
            "cached_tokens": 0,
        },
        "alpha-model": {
            "input_tokens": 123456,
            "output_tokens": 7890,
            "cached_tokens": 1000,
        },
    }

    rows = format_token_usage_by_model(by_model)
    # Deterministic ordering: sorted by model name, exact rendered lines.
    assert rows == [
        ("alpha-model", "123,456 in (1,000 cached) / 7,890 out"),
        ("zeta-model", "10 in / 5 out"),
    ]
    # Parity: every row is exactly the shared single-usage format.
    for model, line in rows:
        assert line == format_token_usage(by_model[model])


def test_format_token_usage_by_model_empty_and_absent():
    """An empty (or absent) mapping yields no rows."""
    from klea_utils.ui.state import format_token_usage_by_model

    assert format_token_usage_by_model({}) == []
    assert format_token_usage_by_model(None) == []


def _flatten_usage_groups(groups):
    """Flatten a provider > model > effort grouping into leaf rows."""
    return [
        (provider, model, effort, usage)
        for provider, models in groups.items()
        for model, efforts in models.items()
        for effort, usage in efforts.items()
    ]


def test_parse_usage_key_splits_provider_model_and_effort():
    from klea_utils.ui.state import parse_usage_key

    assert parse_usage_key("opencode-go:gpt-5-6-luna#high") == (
        "opencode-go",
        "gpt-5-6-luna",
        "high",
    )


def test_parse_usage_key_without_variant_uses_default_effort():
    from klea_utils.ui.state import DEFAULT_EFFORT_LABEL, parse_usage_key

    provider, model, effort = parse_usage_key("openai:gpt-4o")
    assert (provider, model) == ("openai", "gpt-4o")
    assert effort == DEFAULT_EFFORT_LABEL


def test_group_usage_by_model_keeps_two_efforts_apart():
    """Two efforts of one model stay separate buckets, the default one first."""
    from klea_utils.ui.state import (
        DEFAULT_EFFORT_LABEL,
        TokenUsage,
        group_usage_by_model,
    )

    usage = TokenUsage(
        input_tokens=10, output_tokens=5, cached_tokens=0, total_tokens=15
    )
    base = "openai:gpt-5.6-sol"
    variant = f"{base}#high"

    rows = _flatten_usage_groups(group_usage_by_model({base: usage, variant: usage}))

    assert [(provider, model, effort) for provider, model, effort, _ in rows] == [
        ("openai", "gpt-5.6-sol", DEFAULT_EFFORT_LABEL),
        ("openai", "gpt-5.6-sol", "high"),
    ]
    assert all(row_usage == usage for *_, row_usage in rows)


def test_group_usage_by_model_orders_providers_models_and_efforts():
    """Provider, model and effort ordering is deterministic, default first."""
    from klea_utils.ui.state import (
        DEFAULT_EFFORT_LABEL,
        TokenUsage,
        group_usage_by_model,
    )

    usage = TokenUsage(input_tokens=1, output_tokens=1, cached_tokens=0, total_tokens=2)
    rows = _flatten_usage_groups(
        group_usage_by_model(
            {
                "openai:zeta-model#high": usage,
                "openai:alpha-model": usage,
                "openai:zeta-model": usage,
                "anthropic:model-a": usage,
            }
        )
    )

    assert [(provider, model, effort) for provider, model, effort, _ in rows] == [
        ("anthropic", "model-a", DEFAULT_EFFORT_LABEL),
        ("openai", "alpha-model", DEFAULT_EFFORT_LABEL),
        ("openai", "zeta-model", DEFAULT_EFFORT_LABEL),
        ("openai", "zeta-model", "high"),
    ]


def test_group_usage_by_model_empty_and_absent():
    """An empty (or absent) mapping yields no groups."""
    from klea_utils.ui.state import group_usage_by_model

    assert group_usage_by_model({}) == {}
    assert group_usage_by_model(None) == {}


def test_chat_indicator_open_elsewhere_precedence():
    """Presence open-elsewhere marks a row below run/awaiting indicators."""
    assert chat_indicator(
        streaming=False,
        awaiting=False,
        pinned=False,
        active=False,
        open_elsewhere=True,
    ) == ("icon", "devices", "text-warning")
    assert chat_indicator(
        streaming=True,
        awaiting=False,
        pinned=False,
        active=False,
        open_elsewhere=True,
    ) == ("spinner", "", "w-4 h-4")
    assert chat_indicator(
        streaming=False,
        awaiting=True,
        pinned=False,
        active=False,
        open_elsewhere=True,
    ) == ("icon", "help_outline", "text-amber")
    assert chat_indicator(
        streaming=False,
        awaiting=False,
        pinned=False,
        active=False,
        active_elsewhere=True,
        open_elsewhere=True,
    ) == ("icon", "sync", "text-warning animate-spin")
    assert chat_indicator(
        streaming=False,
        awaiting=False,
        pinned=True,
        active=False,
        open_elsewhere=True,
    ) == ("icon", "devices", "text-warning")


def _fake_client_transport(monkeypatch, handler):
    """Install a fake ``httpx.AsyncClient`` and return recorded requests."""
    import klea_utils.ui.client as client_module

    calls = []

    class _FakeResponse:
        def __init__(self, status_code: int, payload):
            self.status_code = status_code
            self._payload = payload
            self.text = str(payload)

        def json(self):
            return self._payload

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def _request(self, method: str, url: str, **kwargs):
            calls.append({"method": method, "url": url, **kwargs})
            status_code, payload = handler(method, url, kwargs)
            return _FakeResponse(status_code, payload)

        async def get(self, url: str, **kwargs):
            return await self._request("GET", url, **kwargs)

        async def put(self, url: str, **kwargs):
            return await self._request("PUT", url, **kwargs)

        async def post(self, url: str, **kwargs):
            return await self._request("POST", url, **kwargs)

        async def delete(self, url: str, **kwargs):
            return await self._request("DELETE", url, **kwargs)

    monkeypatch.setattr(client_module.httpx, "AsyncClient", _FakeAsyncClient)
    return calls


async def test_presence_helpers_send_client_header(monkeypatch):
    """register/heartbeat/release send the client-id header to /presence."""
    from klea_utils.ui.client import (
        CLIENT_ID_HEADER,
        heartbeat_chat_presence,
        register_chat_presence,
        release_chat_presence,
    )

    calls = _fake_client_transport(
        monkeypatch, lambda method, url, kwargs: (200, {"status": "ok"})
    )

    assert await register_chat_presence("http://backend", "u1", "c1", "cid1") is True
    assert await heartbeat_chat_presence("http://backend", "u1", "c1", "cid1") is True
    assert await release_chat_presence("http://backend", "u1", "cid1") is True

    assert [call["method"] for call in calls] == ["PUT", "PUT", "DELETE"]
    for call in calls[:2]:
        assert call["url"] == "http://backend/chat/u1/presence"
        assert call["json"] == {"chat_id": "c1"}
        assert call["headers"] == {CLIENT_ID_HEADER: "cid1"}
    assert calls[2]["url"] == "http://backend/chat/u1/presence"
    assert calls[2]["headers"] == {CLIENT_ID_HEADER: "cid1"}


async def test_presence_helpers_without_client_id_make_no_request(monkeypatch):
    """An empty client id is a no-op for the presence helpers."""
    from klea_utils.ui.client import (
        heartbeat_chat_presence,
        register_chat_presence,
        release_chat_presence,
    )

    calls = _fake_client_transport(
        monkeypatch, lambda method, url, kwargs: (200, {"status": "ok"})
    )

    assert await register_chat_presence("http://backend", "u1", "c1", "") is False
    assert await heartbeat_chat_presence("http://backend", "u1", "c1", "") is False
    assert await release_chat_presence("http://backend", "u1", "") is False
    assert calls == []


async def test_fetch_chats_and_delete_send_client_header(monkeypatch):
    """fetch_chats and delete_chat_on_server pass the client-id header."""
    from klea_utils.ui.client import (
        CLIENT_ID_HEADER,
        delete_chat_on_server,
        fetch_chats,
    )

    status = 200

    def handler(method, url, kwargs):
        if method == "GET":
            return 200, [{"chat_id": "c1", "title": "Chat", "open_elsewhere": True}]
        return status, {"status": "ok"}

    calls = _fake_client_transport(monkeypatch, handler)

    rows = await fetch_chats("http://backend", "u1", client_id="cid1")
    assert rows[0]["open_elsewhere"] is True
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "http://backend/chat/u1"
    assert calls[0]["headers"] == {CLIENT_ID_HEADER: "cid1"}

    assert await delete_chat_on_server("http://backend", "u1", "c1", client_id="cid1")
    assert calls[1]["method"] == "DELETE"
    assert calls[1]["url"] == "http://backend/chat/u1/c1"
    assert calls[1]["headers"] == {CLIENT_ID_HEADER: "cid1"}

    status = 409
    assert not await delete_chat_on_server(
        "http://backend", "u1", "c1", client_id="cid1"
    )


async def test_hydrate_chats_records_open_elsewhere(monkeypatch):
    """hydrate_chats propagates the server's open_elsewhere flag."""
    from klea_utils.ui.client import CLIENT_ID_HEADER, hydrate_chats
    from klea_utils.ui.state import chats as state_chats

    user_id = "client-test-user"
    chat_id = "c1"

    def handler(method, url, kwargs):
        if url.endswith(f"/chat/{user_id}"):
            return 200, [
                {
                    "chat_id": chat_id,
                    "title": "Chat",
                    "created_at": 1.0,
                    "preview": "hello",
                    "active": False,
                    "open_elsewhere": True,
                }
            ]
        if url.endswith(("/messages", "/events")):
            return 200, []
        if url.endswith("/context"):
            return 200, {
                "context": {},
                "usage": {},
                "usage_by_model": {},
                "pending_interrupt": None,
            }
        return 404, {}

    calls = _fake_client_transport(monkeypatch, handler)
    try:
        await hydrate_chats("http://backend", user_id, client_id="cid1")
        chat = state_chats[f"{user_id}:{chat_id}"]
        assert chat["open_elsewhere"] is True
        assert chat["active"] is False
        assert calls[0]["headers"] == {CLIENT_ID_HEADER: "cid1"}
    finally:
        for key in list(state_chats):
            if key.startswith(f"{user_id}:"):
                state_chats.pop(key, None)
