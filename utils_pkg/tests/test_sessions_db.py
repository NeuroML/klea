#!/usr/bin/env python3
"""
Tests for the SQLite session store's per-user default model overrides.

File: tests/test_sessions_db.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import itertools
import logging
import sqlite3

import pytest
from klea_utils.api.sessions_db import (
    CHAT_PREVIEW_MAX_CHARS,
    SessionStore,
    resolve_credential_ttl_seconds,
)

logger = logging.getLogger(__name__)


@pytest.fixture
def store(tmp_path):
    _store = SessionStore(str(tmp_path / "sessions.db"))
    yield _store
    _store.close()


def test_session_overrides_empty_by_default(store):
    """A user with no stored defaults returns an empty mapping."""
    assert store.get_session_overrides("u1") == {}


def test_set_and_get_session_override(store):
    """A stored per-user default is returned keyed by role."""
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    logger.info("stored chat default for u1")
    assert store.get_session_overrides("u1") == {"chat": {"model": "ollama:qwen3"}}


def test_set_session_override_replaces_role(store):
    """Setting a role again replaces only that role's config."""
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    store.set_session_override("u1", "plan", {"model": "ollama:qwen3:0.6b"})
    store.set_session_override("u1", "chat", {"model": "openai:gpt-4o"})
    assert store.get_session_overrides("u1") == {
        "chat": {"model": "openai:gpt-4o"},
        "plan": {"model": "ollama:qwen3:0.6b"},
    }


def test_clear_session_override_removes_single_role(store):
    """Clearing a role leaves the other defaults intact."""
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    store.set_session_override("u1", "plan", {"model": "ollama:qwen3:0.6b"})
    store.clear_session_override("u1", "chat")
    assert store.get_session_overrides("u1") == {"plan": {"model": "ollama:qwen3:0.6b"}}


def test_clear_session_overrides_removes_all(store):
    """Clearing all defaults empties the user's mapping."""
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    store.clear_session_overrides("u1")
    assert store.get_session_overrides("u1") == {}


def test_session_overrides_are_per_user(store):
    """Defaults are isolated per user."""
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    store.set_session_override("u2", "chat", {"model": "openai:gpt-4o"})
    assert store.get_session_overrides("u1")["chat"]["model"] == "ollama:qwen3"
    assert store.get_session_overrides("u2")["chat"]["model"] == "openai:gpt-4o"


def test_store_is_role_agnostic(store):
    """The store validates no role names: it never sees the graph.

    An arbitrary role key round-trips verbatim at both scopes, documenting
    that valid roles belong to the callers (and their graph), not to
    SessionStore, which has no access to ``llm_models``.
    """
    mystery = {"model": "ollama:qwen3"}
    store.create_chat("u1", "c1")
    store.set_session_override("u1", "mystery", mystery)
    store.set_override("u1", "c1", "mystery", mystery)
    assert store.get_session_overrides("u1") == {"mystery": mystery}
    assert store.get_overrides("u1", "c1") == {"mystery": mystery}

    store.clear_session_override("u1", "mystery")
    store.delete_chat("u1", "c1")
    assert store.get_session_overrides("u1") == {}
    assert store.get_overrides("u1", "c1") == {}


def test_delete_user_chats_clears_session_overrides(store):
    """Deleting a user session also drops its default overrides."""
    store.create_chat("u1", "c1")
    store.set_override("u1", "c1", "chat", {"model": "ollama:qwen3"})
    store.set_session_override("u1", "chat", {"model": "ollama:qwen3"})
    store.delete_user_chats("u1")
    assert store.get_session_overrides("u1") == {}
    assert store.get_overrides("u1", "c1") == {}
    assert store.get_chat("u1", "c1") is None


def test_rename_chat_reports_missing_chat(store):
    """Renaming a missing chat returns False; an existing chat returns True."""
    assert store.rename_chat("u1", "nope", "x") is False
    store.create_chat("u1", "c1")
    assert store.rename_chat("u1", "c1", "New") is True
    assert store.get_chat("u1", "c1")["title"] == "New"


def test_credential_empty_by_default(store):
    """A provider with no stored credential returns None."""
    assert store.get_credential("u1", "openai") is None


def test_set_and_get_credential(store):
    """A stored provider credential is returned."""
    store.set_credential("u1", "openai", "", "sk-oai")
    logger.info("stored openai credential for u1")
    assert store.get_credential("u1", "openai") == "sk-oai"


def test_set_credential_replaces(store):
    """Setting a credential again replaces the previous secret."""
    store.set_credential("u1", "openai", "", "sk-old")
    store.set_credential("u1", "openai", "", "sk-new")
    assert store.get_credential("u1", "openai") == "sk-new"


def test_credentials_are_endpoint_scoped(store):
    """Two custom endpoints under the same provider are distinct scopes."""
    store.set_credential("u1", "custom", "https://a/v1", "sk-a")
    store.set_credential("u1", "custom", "https://b/v1", "sk-b")
    assert store.get_credential("u1", "custom", "https://a/v1") == "sk-a"
    assert store.get_credential("u1", "custom", "https://b/v1") == "sk-b"


def test_credentials_are_per_user(store):
    """Credentials are isolated per user."""
    store.set_credential("u1", "openai", "", "sk-u1")
    store.set_credential("u2", "openai", "", "sk-u2")
    assert store.get_credential("u1", "openai") == "sk-u1"
    assert store.get_credential("u2", "openai") == "sk-u2"


def test_list_credentials(store):
    """Listing returns every provider(+endpoint) scope with its secret."""
    store.set_credential("u1", "openai", "", "sk-oai")
    store.set_credential("u1", "custom", "https://a/v1", "sk-a")
    creds = {
        (c["provider"], c["endpoint"]): c["secret"]
        for c in store.list_credentials("u1")
    }
    assert creds == {("openai", ""): "sk-oai", ("custom", "https://a/v1"): "sk-a"}


def test_clear_credential_removes_single_scope(store):
    """Clearing one scope leaves the others intact."""
    store.set_credential("u1", "openai", "", "sk-oai")
    store.set_credential("u1", "anthropic", "", "sk-ant")
    store.clear_credential("u1", "openai")
    assert store.get_credential("u1", "openai") is None
    assert store.get_credential("u1", "anthropic") == "sk-ant"


def test_clear_credentials_removes_all(store):
    """Clearing all credentials empties the user's list."""
    store.set_credential("u1", "openai", "", "sk-oai")
    store.clear_credentials("u1")
    assert store.list_credentials("u1") == []


def test_delete_user_chats_clears_credentials(store):
    """Deleting a user session also drops its credentials."""
    store.set_credential("u1", "openai", "", "sk-oai")
    store.delete_user_chats("u1")
    assert store.list_credentials("u1") == []


def test_resolve_credential_ttl_defaults_to_seven_days(monkeypatch):
    """With no env override the TTL is seven days."""
    monkeypatch.delenv("KLEA_CREDENTIAL_TTL_DAYS", raising=False)
    assert resolve_credential_ttl_seconds() == 7 * 24 * 3600


def test_resolve_credential_ttl_from_days(monkeypatch):
    """A day value is converted to seconds."""
    monkeypatch.setenv("KLEA_CREDENTIAL_TTL_DAYS", "1")
    assert resolve_credential_ttl_seconds() == 24 * 3600


def test_resolve_credential_ttl_zero_disables(monkeypatch):
    """Zero disables expiry."""
    monkeypatch.setenv("KLEA_CREDENTIAL_TTL_DAYS", "0")
    assert resolve_credential_ttl_seconds() == 0.0


def test_resolve_credential_ttl_invalid_falls_back(monkeypatch):
    """An unparseable value falls back to the default."""
    monkeypatch.setenv("KLEA_CREDENTIAL_TTL_DAYS", "nonsense")
    assert resolve_credential_ttl_seconds() == 7 * 24 * 3600


def test_purge_expired_credentials(store, monkeypatch):
    """Credentials unused beyond the TTL are removed (secret included)."""
    store.set_credential("u1", "openai", "", "sk")
    future = store._now() + 8 * 24 * 3600
    monkeypatch.setattr(store, "_now", lambda: future)
    assert store.purge_expired_credentials() == 1
    assert store.get_credential("u1", "openai") is None


def test_purge_keeps_recent_credentials(store):
    """A freshly used credential is not purged."""
    store.set_credential("u1", "openai", "", "sk")
    assert store.purge_expired_credentials() == 0
    assert store.get_credential("u1", "openai") == "sk"


def test_ttl_zero_disables_purge(tmp_path, monkeypatch):
    """A zero TTL keeps credentials indefinitely."""
    _store = SessionStore(str(tmp_path / "ttl0.db"), credential_ttl_seconds=0)
    try:
        _store.set_credential("u1", "openai", "", "sk")
        future = _store._now() + 365 * 24 * 3600
        monkeypatch.setattr(_store, "_now", lambda: future)
        assert _store.purge_expired_credentials() == 0
        assert _store.get_credential("u1", "openai") == "sk"
    finally:
        _store.close()


def test_touch_credential_throttled_then_bumps(store, monkeypatch):
    """touch_credential is throttled, then bumps last_used_at once due."""
    store.set_credential("u1", "openai", "", "sk")
    first = store.list_credentials("u1")[0]["last_used_at"]
    # Within the throttle window: no write.
    store.touch_credential("u1", "openai")
    assert store.list_credentials("u1")[0]["last_used_at"] == first
    # Past the window: last_used_at is bumped.
    future = first + 2 * 3600
    monkeypatch.setattr(store, "_now", lambda: future)
    store.touch_credential("u1", "openai")
    assert store.list_credentials("u1")[0]["last_used_at"] == future


def _events() -> list[dict]:
    """A small UI-event batch (a query marker + two pane events)."""
    return [
        {"type": "query", "text": "hi", "stamp": "10:00:00"},
        {"type": "inspect", "node": "Plan", "data": {"summary": "s"}},
        {"type": "state", "node": "Plan", "data": {"key": "plan"}},
    ]


def test_chat_events_round_trip_in_order(store):
    """Stored events come back whole, in insertion order."""
    store.add_chat_events("u1", "c1", _events())
    assert store.get_chat_events("u1", "c1") == _events()


def test_chat_events_round_trip_verbatim_with_content(store):
    """An event carrying a nested content block reloads verbatim."""
    events = [
        {
            "type": "state",
            "node": "Plan",
            "data": {
                "key": "plan",
                "display": "[x] Step 1",
                "content_version": 1,
                "content": [{"kind": "items", "items": [{"text": "alpha"}]}],
            },
        }
    ]
    store.add_chat_events("u1", "c1", events)
    assert store.get_chat_events("u1", "c1") == events


def test_chat_events_empty_is_a_noop(store):
    """An empty batch stores nothing."""
    store.add_chat_events("u1", "c1", [])
    assert store.get_chat_events("u1", "c1") == []


def test_chat_events_are_per_chat(store):
    """Events are isolated per chat."""
    store.add_chat_events("u1", "c1", _events())
    store.add_chat_events("u1", "c2", [{"type": "query", "text": "other"}])
    assert store.get_chat_events("u1", "c1") == _events()
    assert store.get_chat_events("u1", "c2") == [{"type": "query", "text": "other"}]


def test_delete_chat_purges_events(store):
    """Deleting a chat drops its UI events (but not another chat's)."""
    store.create_chat("u1", "c1")
    store.create_chat("u1", "c2")
    store.add_chat_events("u1", "c1", _events())
    store.add_chat_events("u1", "c2", [{"type": "query", "text": "keep"}])
    store.delete_chat("u1", "c1")
    assert store.get_chat_events("u1", "c1") == []
    assert store.get_chat_events("u1", "c2") == [{"type": "query", "text": "keep"}]


def test_delete_user_chats_purges_events(store):
    """Deleting a user's chats drops its UI events."""
    store.create_chat("u1", "c1")
    store.add_chat_events("u1", "c1", _events())
    store.delete_user_chats("u1")
    assert store.get_chat_events("u1", "c1") == []


def test_list_chats_preview_uses_the_first_user_message(store):
    """The list preview is the first user query, not an earlier assistant row."""
    store.create_chat("u1", "c1", "First chat")
    store.add_message("u1", "c1", "assistant", "welcome")
    store.add_message("u1", "c1", "user", "what is X?")
    store.add_message("u1", "c1", "user", "and Y?")

    chats = store.list_chats("u1")

    assert chats[0]["preview"] == "what is X?"


def test_list_chats_preview_is_none_without_messages(store):
    """A freshly created chat has no preview yet."""
    store.create_chat("u1", "c1", "Empty")

    assert store.list_chats("u1")[0]["preview"] is None


def test_create_chat_stores_an_empty_title(store):
    """An empty title is stored empty; the slug fallback is read-side only."""
    store.create_chat("u1", "stragic-tody")

    raw = store._conn.execute(
        "SELECT title FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
        ("u1", "stragic-tody"),
    ).fetchone()
    assert dict(raw)["title"] == ""
    # Readers still render a readable Title-Cased fallback.
    assert store.get_chat("u1", "stragic-tody")["title"] == "Stragic Tody"
    assert store.list_chats("u1")[0]["title"] == "Stragic Tody"


def test_list_chats_preview_is_truncated(store):
    """The preview is bounded server-side."""
    store.create_chat("u1", "c1", "Long")
    store.add_message("u1", "c1", "user", "x" * (CHAT_PREVIEW_MAX_CHARS + 50))

    preview = store.list_chats("u1")[0]["preview"]

    assert len(preview) == CHAT_PREVIEW_MAX_CHARS


def test_add_message_bumps_updated_at_so_continue_picks_the_last_used_chat(
    store, monkeypatch
):
    """Persisting a message advances ``updated_at``, so ``--continue`` picks it.

    ``list_chats`` orders by ``updated_at`` (``--continue`` resumes the first
    row), so a chat that just received a message must outrank a later-created
    chat that has stayed unused.
    """
    ticks = itertools.count(1000.0)
    monkeypatch.setattr(store, "_now", lambda: next(ticks))
    store.create_chat("u1", "older-used", "Older but used")
    store.create_chat("u1", "newer-unused", "Newer but unused")

    store.add_message("u1", "older-used", "user", "still working on this")

    chats = store.list_chats("u1")

    assert chats[0]["chat_id"] == "older-used"
    assert chats[1]["chat_id"] == "newer-unused"


def test_updated_at_stays_at_creation_time_until_a_message_is_persisted(store):
    """An untouched chat keeps ``updated_at == created_at``."""
    store.create_chat("u1", "c1")

    chat = store.get_chat("u1", "c1")

    assert chat["updated_at"] == chat["created_at"]


def _freelist_count(db_path: str) -> int:
    """Read ``PRAGMA freelist_count`` from a fresh connection to *db_path*."""
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    finally:
        conn.close()


def _row_count(db_path: str, sql: str) -> int:
    """Run the single-value *sql* on a fresh connection to *db_path*."""
    conn = sqlite3.connect(db_path)
    try:
        return int(conn.execute(sql).fetchone()[0])
    finally:
        conn.close()


def _fill_chat(store: SessionStore, user_id: str = "u1", chat_id: str = "c1") -> None:
    """Create *chat_id* and insert enough rows to span several pages."""
    store.create_chat(user_id, chat_id)
    for index in range(200):
        store.add_message(user_id, chat_id, "user", f"row {index} " + "x" * 200)


def test_delete_chat_reclaims_space(tmp_path):
    """Deleting a chat's rows vacuums the freed pages away."""
    db_path = str(tmp_path / "reclaim.db")
    store = SessionStore(db_path)
    try:
        store._vacuum_min_free_pages = 1
        _fill_chat(store)
        assert _freelist_count(db_path) == 0

        store.delete_chat("u1", "c1")

        assert _row_count(db_path, "SELECT COUNT(*) FROM messages") == 0
        assert _row_count(db_path, "SELECT COUNT(*) FROM chat_sessions") == 0
        assert _freelist_count(db_path) == 0
    finally:
        store.close()


def test_vacuum_threshold_gates_reclamation(tmp_path):
    """A zero threshold skips the vacuum; an explicit call still runs it."""
    db_path = str(tmp_path / "gated.db")
    store = SessionStore(db_path)
    try:
        store._vacuum_min_free_pages = 0
        _fill_chat(store)

        store.delete_chat("u1", "c1")

        assert _row_count(db_path, "SELECT COUNT(*) FROM messages") == 0
        assert _freelist_count(db_path) > 0

        assert store.vacuum(min_free_pages=1) is True
        assert _freelist_count(db_path) == 0
        assert store.vacuum(min_free_pages=0) is False
    finally:
        store.close()
