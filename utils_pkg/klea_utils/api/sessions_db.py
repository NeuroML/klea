#!/usr/bin/env python3
"""
Persistent SQLite-backed store for chat session data.

Manages four tables alongside the LangGraph checkpoint DB:
    - chat_sessions (chat metadata, listing, and per-chat model overrides)
    - session_overrides (per-user default model overrides)
    - user_credentials (per-user provider API credentials)
    - messages (curated Q&A history for chat display)

There is no separate ``state`` table.  Graph state (plan, goal,
tool_status, ...) is read directly from the latest LangGraph checkpoint
via ``graph.aget_state(thread_id)`` -- the checkpoint DB is the
canonical source and already stores the full deserialised state with no
serialization round-trip.

See ``devdocs/adr/0023-sqlite-checkpointer.md`` and
``devdocs/system/api-sse-sequence.md``; ADR-0042 (credentials/defaults).

File: klea_utils/api/sessions_db.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import json
import logging
import os
import sqlite3
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from klea_utils.graph.base import (
    _apply_sqlite_pragmas,
    resolve_vacuum_min_free_pages,
)

logger = logging.getLogger(__name__)

#: Default lifetime for an unused per-user API credential.  Credentials
#: untouched for longer are purged so plaintext keys are not retained
#: indefinitely.
DEFAULT_CREDENTIAL_TTL_SECONDS = 7 * 24 * 60 * 60

#: Env var overriding the credential TTL, in days (``0`` disables expiry).
CREDENTIAL_TTL_ENV_VAR = "KLEA_CREDENTIAL_TTL_DAYS"

#: Minimum gap between opportunistic credential purges.
CREDENTIAL_PURGE_INTERVAL_SECONDS = 60 * 60

#: Minimum gap between ``last_used_at`` bumps for a credential.
CREDENTIAL_TOUCH_INTERVAL_SECONDS = 60 * 60

#: Maximum characters of a chat's first user query returned as its list
#: ``preview``.  Bounds the session-list payload and the frontends' display.
CHAT_PREVIEW_MAX_CHARS = 200


def resolve_credential_ttl_seconds() -> float:
    """Resolve the credential TTL (seconds) from the environment.

    Reads :data:`CREDENTIAL_TTL_ENV_VAR` (days).  A missing/invalid value
    falls back to :data:`DEFAULT_CREDENTIAL_TTL_SECONDS`; ``0`` or a
    negative value disables expiry.
    """
    raw = os.environ.get(CREDENTIAL_TTL_ENV_VAR, "").strip()
    if not raw:
        return float(DEFAULT_CREDENTIAL_TTL_SECONDS)
    try:
        days = float(raw)
    except ValueError:
        logger.warning(
            "Invalid %s=%r; using default %d days",
            CREDENTIAL_TTL_ENV_VAR,
            raw,
            DEFAULT_CREDENTIAL_TTL_SECONDS // (24 * 60 * 60),
        )
        return float(DEFAULT_CREDENTIAL_TTL_SECONDS)
    if days <= 0:
        return 0.0
    return days * 24 * 60 * 60


class SessionStore:
    """SQLite-backed persistent store for chat session data.

    All public methods are thread-safe.  The store auto-creates its schema
    on first connection.

    :param db_path: Filesystem path to the SQLite database file.
    """

    _SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS chat_sessions (
        user_id     TEXT NOT NULL,
        chat_id     TEXT NOT NULL,
        title       TEXT NOT NULL DEFAULT '',
        created_at  REAL NOT NULL,
        updated_at  REAL NOT NULL,
        overrides   TEXT NOT NULL DEFAULT '{}',  -- JSON blob: {"rag":{"model":...,},"guard":{...}}
        PRIMARY KEY (user_id, chat_id)
    );

    -- State is NOT stored here.  Read from LangGraph checkpoint
    -- via ``graph.aget_state(thread_id)`` instead.

    -- Per-user default model overrides, applied to every chat below any
    -- per-chat overrides.  Keyed by user alone (no chat).  JSON blob:
    -- {"rag":{"model":...,},"guard":{...}}
    CREATE TABLE IF NOT EXISTS session_overrides (
        user_id     TEXT PRIMARY KEY,
        overrides   TEXT NOT NULL DEFAULT '{}'
    );

    -- Per-user API credentials, keyed by provider (plus the endpoint for
    -- custom / explicit-URL models).  Secrets are stored in plaintext,
    -- mirroring the opencode config behaviour; the API never returns them
    -- raw (only a masked suffix).  ``last_used_at`` drives the unused-key
    -- TTL purge (see ``purge_expired_credentials``).
    CREATE TABLE IF NOT EXISTS user_credentials (
        user_id      TEXT NOT NULL,
        provider     TEXT NOT NULL,
        endpoint     TEXT NOT NULL DEFAULT '',
        secret       TEXT NOT NULL,
        created_at   REAL NOT NULL DEFAULT 0,
        last_used_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (user_id, provider, endpoint)
    );

    CREATE INDEX IF NOT EXISTS idx_user_credentials_last_used
        ON user_credentials(last_used_at);

    CREATE TABLE IF NOT EXISTS messages (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     TEXT NOT NULL,
        chat_id     TEXT NOT NULL,
        role        TEXT NOT NULL,
        content     TEXT NOT NULL,
        metadata    TEXT,
        created_at  REAL NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_messages_chat
        ON messages(user_id, chat_id, created_at);

    -- Per-chat UI events: the stream-time projection the frontends replay to
    -- rebuild the inspection/status panes on load (ADR-0032 update).  Only
    -- UI-relevant event types are stored; ``payload`` is the full event JSON
    -- and rows are read back in insertion order (``id``).
    CREATE TABLE IF NOT EXISTS chat_events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id     TEXT NOT NULL,
        chat_id     TEXT NOT NULL,
        type        TEXT NOT NULL,
        payload     TEXT NOT NULL,
        created_at  REAL NOT NULL
    );

    CREATE INDEX IF NOT EXISTS idx_chat_events_chat
        ON chat_events(user_id, chat_id, id);

    """

    def __init__(
        self,
        db_path: str | Path,
        credential_ttl_seconds: float | None = None,
    ) -> None:
        self._path = Path(db_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(self._path), check_same_thread=False, timeout=5.0
        )
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        # Unused-credential TTL.  ``None`` resolves from the environment
        # (KLEA_CREDENTIAL_TTL_DAYS); <=0 disables expiry.
        self._credential_ttl_seconds = (
            resolve_credential_ttl_seconds()
            if credential_ttl_seconds is None
            else float(credential_ttl_seconds)
        )
        # Timestamp of the last opportunistic purge (0 forces one on first use).
        self._last_credential_purge = 0.0
        # Minimum number of free pages before a delete-triggered VACUUM runs
        # (see ``vacuum``); ``<= 0`` disables it.  Resolved from the
        # environment like the credential TTL above.
        self._vacuum_min_free_pages = resolve_vacuum_min_free_pages()
        # Improve concurrency and durability for threaded access.  The
        # PRAGMAs are shared with the checkpoint store (see
        # ``klea_utils.graph.base.SQLITE_PRAGMAS``) so both databases use the
        # same WAL / synchronous / busy-timeout / foreign-key policy.
        try:
            _apply_sqlite_pragmas(self._conn)
        except sqlite3.Error as exc:
            logger.warning(f"Failed to set PRAGMAs: {exc}")
        self._conn.executescript(self._SCHEMA_SQL)
        self._conn.commit()
        logger.debug("SessionStore opened at %s", self._path)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _now(self) -> float:
        return datetime.now(UTC).timestamp()

    def _json_dumps(self, obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False)

    def _json_loads(self, raw: str | None) -> Any:
        if raw is None:
            return {}
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning(
                f"Corrupt JSON in DB, returning empty dict: {exc!r} raw={raw!r}"
            )
            return {}

    # ------------------------------------------------------------------
    # Chat sessions
    # ------------------------------------------------------------------

    def list_chats(self, user_id: str) -> list[dict[str, Any]]:
        """Return all chats for *user_id*, newest first.

        Each row carries a ``preview``: the first persisted **user** message,
        truncated to :data:`CHAT_PREVIEW_MAX_CHARS`.  It gives the frontends a
        human-readable idea of what the chat is about without fetching every
        chat's messages.  ``None`` when the chat has no user message yet (a
        freshly created chat).

        Each row's ``title`` is the stored title when non-empty, otherwise a
        human-readable label derived from the chat id.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT cs.*, ("
                "  SELECT substr(m.content, 1, ?) FROM messages m"
                "  WHERE m.user_id = cs.user_id AND m.chat_id = cs.chat_id"
                "    AND m.role = 'user'"
                "  ORDER BY m.created_at ASC, m.id ASC LIMIT 1"
                ") AS preview "
                "FROM chat_sessions cs WHERE cs.user_id = ? "
                "ORDER BY cs.updated_at DESC",
                (CHAT_PREVIEW_MAX_CHARS, user_id),
            ).fetchall()
        result = [dict(r) for r in rows]
        for row in result:
            stored_title = row.get("title") or ""
            row["title"] = self._display_title(row.get("chat_id", ""), stored_title)
            if not stored_title.strip():
                logger.debug(
                    "list_chats(%s): derived title %r for chat %s",
                    user_id,
                    row["title"],
                    row.get("chat_id"),
                )
        logger.debug("list_chats(%s): %d chat(s)", user_id, len(result))
        return result

    def get_chat(self, user_id: str, chat_id: str) -> dict[str, Any] | None:
        """Return a single chat or ``None``.

        An empty stored title is rendered as a human-readable label derived
        from the chat id.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
        result = dict(row) if row else None
        if result is not None:
            stored_title = result.get("title") or ""
            result["title"] = self._display_title(chat_id, stored_title)
            if not stored_title.strip():
                logger.debug(
                    "get_chat(%s, %s): derived title %r",
                    user_id,
                    chat_id,
                    result["title"],
                )
        logger.debug(
            "get_chat(%s, %s): %s", user_id, chat_id, "found" if result else "not found"
        )
        return result

    def _display_title(self, chat_id: str, title: str) -> str:
        """Derive a human-readable label from a coolname slug when no title is stored."""
        return (
            title.strip()
            or " ".join(
                p.capitalize() for p in chat_id.replace("_", "-").split("-") if p
            )
            or chat_id
        )

    def create_chat(self, user_id: str, chat_id: str, title: str = "") -> None:
        """Insert a chat row if it does not already exist.

        The stored ``title`` may be empty; readers (``list_chats``/
        ``get_chat``) render an empty title as a human-readable label derived
        from the chat id.
        """
        now = self._now()
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO chat_sessions "
                "(user_id, chat_id, title, created_at, updated_at, overrides) "
                "VALUES (?, ?, ?, ?, ?, '{}')",
                (user_id, chat_id, title.strip(), now, now),
            )
            self._conn.commit()
        logger.debug("create_chat(%s, %s, title=%r)", user_id, chat_id, title)

    def delete_chat(self, user_id: str, chat_id: str) -> None:
        """Remove a chat and all its associated data."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            self._conn.execute(
                "DELETE FROM messages WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            self._conn.execute(
                "DELETE FROM chat_events WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            )
            self._conn.commit()
            self._vacuum_locked()
        logger.debug("delete_chat(%s, %s)", user_id, chat_id)

    def delete_user_chats(self, user_id: str) -> None:
        """Remove all chats, messages, overrides, and credentials for a user."""
        with self._lock:
            self._conn.execute("DELETE FROM messages WHERE user_id = ?", (user_id,))
            self._conn.execute("DELETE FROM chat_events WHERE user_id = ?", (user_id,))
            self._conn.execute(
                "DELETE FROM chat_sessions WHERE user_id = ?", (user_id,)
            )
            self._conn.execute(
                "DELETE FROM session_overrides WHERE user_id = ?", (user_id,)
            )
            self._conn.execute(
                "DELETE FROM user_credentials WHERE user_id = ?", (user_id,)
            )
            self._conn.commit()
            self._vacuum_locked()
        logger.debug("delete_user_chats(%s)", user_id)

    # ------------------------------------------------------------------
    # Space reclamation (VACUUM)
    # ------------------------------------------------------------------

    def _vacuum_locked(self, min_free_pages: int | None = None) -> bool:
        """Reclaim free pages with ``VACUUM`` (caller holds the lock).

        A full ``VACUUM`` rewrites the whole database file, so it only runs
        when the database actually holds reclaimable pages: the freelist and
        page counts are read first and the rewrite is skipped below the
        threshold.  ``VACUUM`` cannot run inside a transaction, so the
        connection is committed first.  A ``sqlite3.Error`` is logged and
        swallowed -- space reclamation must never fail the delete that
        triggered it.

        :param min_free_pages: Override the configured threshold; ``<= 0``
            disables the vacuum.
        :returns: ``True`` when a ``VACUUM`` actually ran, else ``False``.
        """
        threshold = (
            self._vacuum_min_free_pages
            if min_free_pages is None
            else int(min_free_pages)
        )
        if threshold <= 0:
            return False
        try:
            free_row = self._conn.execute("PRAGMA freelist_count").fetchone()
            free_pages = int(free_row[0]) if free_row else 0
            if free_pages < threshold:
                return False
            page_row = self._conn.execute("PRAGMA page_count").fetchone()
            page_count = int(page_row[0]) if page_row else 0
            size_row = self._conn.execute("PRAGMA page_size").fetchone()
            page_size = int(size_row[0]) if size_row else 0
            # ``VACUUM`` fails inside an implicit transaction, so make sure
            # the statements that freed the pages are committed first.
            self._conn.commit()
            self._conn.execute("VACUUM")
            self._conn.commit()
        except sqlite3.Error as exc:
            logger.warning(f"VACUUM on {self._path} failed: {exc}")
            return False
        logger.info(
            "Vacuumed %s: reclaimed %d free page(s) of %d (%d bytes)",
            self._path,
            free_pages,
            page_count,
            free_pages * page_size,
        )
        return True

    def vacuum(self, *, min_free_pages: int | None = None) -> bool:
        """Reclaim the space freed by deleted rows.

        Runs a full ``VACUUM`` only when the database holds at least
        *min_free_pages* free pages (default: the configured threshold, see
        :func:`klea_utils.graph.base.resolve_vacuum_min_free_pages`), because
        a full rewrite per delete would cost O(database size).

        :param min_free_pages: Override the configured threshold; ``<= 0``
            disables the vacuum.
        :returns: ``True`` when a ``VACUUM`` actually ran, else ``False``.
        """
        with self._lock:
            return self._vacuum_locked(min_free_pages)

    async def avacuum(self, *, min_free_pages: int | None = None) -> bool:
        """Async wrapper around :meth:`vacuum`, run in a worker thread.

        ``VACUUM`` rewrites the file and can take a while on a large
        database, so callers on the event loop should await this rather than
        calling :meth:`vacuum` directly.

        :param min_free_pages: Override the configured threshold; ``<= 0``
            disables the vacuum.
        :returns: ``True`` when a ``VACUUM`` actually ran, else ``False``.
        """
        import asyncio

        return await asyncio.to_thread(self.vacuum, min_free_pages=min_free_pages)

    def rename_chat(self, user_id: str, chat_id: str, title: str) -> bool:
        """Update the display title of a chat.

        :return: ``True`` when a chat row was updated, else ``False``.
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE chat_sessions SET title = ?, updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (title, self._now(), user_id, chat_id),
            )
            updated = cur.rowcount > 0
            self._conn.commit()
        logger.debug("rename_chat(%s, %s, title=%r)", user_id, chat_id, title)
        return updated

    def touch_chat(self, user_id: str, chat_id: str) -> None:
        """Bump ``updated_at`` without changing any other field."""
        with self._lock:
            self._conn.execute(
                "UPDATE chat_sessions SET updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (self._now(), user_id, chat_id),
            )
            self._conn.commit()
        logger.debug("touch_chat(%s, %s)", user_id, chat_id)

    # ------------------------------------------------------------------
    # Async wrappers
    # ------------------------------------------------------------------

    # The store shares one blocking ``sqlite3`` connection guarded by
    # ``self._lock``, so the wrappers below offload the *whole* sync method
    # to a worker thread (never individual statements) and the lock is taken
    # exactly once per operation.

    async def alist_chats(self, user_id: str) -> list[dict[str, Any]]:
        """Async wrapper for :meth:`list_chats`."""
        logger.debug(f"{user_id = }")
        return await asyncio.to_thread(self.list_chats, user_id)

    async def aget_chat(self, user_id: str, chat_id: str) -> dict[str, Any] | None:
        """Async wrapper for :meth:`get_chat`."""
        logger.debug(f"{user_id = }\n{chat_id = }")
        return await asyncio.to_thread(self.get_chat, user_id, chat_id)

    async def acreate_chat(self, user_id: str, chat_id: str, title: str = "") -> None:
        """Async wrapper for :meth:`create_chat`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{title = }")
        await asyncio.to_thread(self.create_chat, user_id, chat_id, title)

    async def arename_chat(self, user_id: str, chat_id: str, title: str) -> bool:
        """Async wrapper for :meth:`rename_chat`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{title = }")
        return await asyncio.to_thread(self.rename_chat, user_id, chat_id, title)

    async def adelete_chat(self, user_id: str, chat_id: str) -> None:
        """Async wrapper for :meth:`delete_chat`."""
        logger.debug(f"{user_id = }\n{chat_id = }")
        await asyncio.to_thread(self.delete_chat, user_id, chat_id)

    async def adelete_user_chats(self, user_id: str) -> None:
        """Async wrapper for :meth:`delete_user_chats`."""
        logger.debug(f"{user_id = }")
        await asyncio.to_thread(self.delete_user_chats, user_id)

    async def aget_messages(self, user_id: str, chat_id: str) -> list[dict[str, Any]]:
        """Async wrapper for :meth:`get_messages`."""
        logger.debug(f"{user_id = }\n{chat_id = }")
        return await asyncio.to_thread(self.get_messages, user_id, chat_id)

    async def aget_chat_events(
        self, user_id: str, chat_id: str
    ) -> list[dict[str, Any]]:
        """Async wrapper for :meth:`get_chat_events`."""
        logger.debug(f"{user_id = }\n{chat_id = }")
        return await asyncio.to_thread(self.get_chat_events, user_id, chat_id)

    async def aadd_message(
        self,
        user_id: str,
        chat_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Async wrapper for :meth:`add_message`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{role = }\n{len(content) = }")
        await asyncio.to_thread(
            self.add_message, user_id, chat_id, role, content, metadata
        )

    async def aadd_messages(
        self, user_id: str, chat_id: str, messages: Sequence[dict[str, Any]]
    ) -> None:
        """Async wrapper for :meth:`add_messages`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{len(messages) = }")
        await asyncio.to_thread(self.add_messages, user_id, chat_id, messages)

    async def aadd_chat_events(
        self, user_id: str, chat_id: str, events: Sequence[dict[str, Any]]
    ) -> None:
        """Async wrapper for :meth:`add_chat_events`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{len(events) = }")
        await asyncio.to_thread(self.add_chat_events, user_id, chat_id, events)

    async def alist_credentials(self, user_id: str) -> list[dict[str, Any]]:
        """Async wrapper for :meth:`list_credentials`."""
        logger.debug(f"{user_id = }")
        return await asyncio.to_thread(self.list_credentials, user_id)

    async def aset_credential(
        self, user_id: str, provider: str, endpoint: str, secret: str
    ) -> None:
        """Async wrapper for :meth:`set_credential`.

        The secret itself is never logged; only its scope is.
        """
        logger.debug(f"{user_id = }\n{provider = }\n{endpoint = }")
        await asyncio.to_thread(
            self.set_credential, user_id, provider, endpoint, secret
        )

    async def aclear_credential(
        self, user_id: str, provider: str, endpoint: str = ""
    ) -> None:
        """Async wrapper for :meth:`clear_credential`."""
        logger.debug(f"{user_id = }\n{provider = }\n{endpoint = }")
        await asyncio.to_thread(self.clear_credential, user_id, provider, endpoint)

    async def aget_session_overrides(self, user_id: str) -> dict[str, dict[str, Any]]:
        """Async wrapper for :meth:`get_session_overrides`."""
        logger.debug(f"{user_id = }")
        return await asyncio.to_thread(self.get_session_overrides, user_id)

    async def aset_session_override(
        self, user_id: str, role: str, config: dict[str, Any]
    ) -> None:
        """Async wrapper for :meth:`set_session_override`."""
        logger.debug(f"{user_id = }\n{role = }")
        await asyncio.to_thread(self.set_session_override, user_id, role, config)

    async def aclear_session_override(self, user_id: str, role: str) -> None:
        """Async wrapper for :meth:`clear_session_override`."""
        logger.debug(f"{user_id = }\n{role = }")
        await asyncio.to_thread(self.clear_session_override, user_id, role)

    async def aget_overrides(
        self, user_id: str, chat_id: str
    ) -> dict[str, dict[str, Any]]:
        """Async wrapper for :meth:`get_overrides`."""
        logger.debug(f"{user_id = }\n{chat_id = }")
        return await asyncio.to_thread(self.get_overrides, user_id, chat_id)

    async def aset_override(
        self, user_id: str, chat_id: str, role: str, config: dict[str, Any]
    ) -> None:
        """Async wrapper for :meth:`set_override`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{role = }")
        await asyncio.to_thread(self.set_override, user_id, chat_id, role, config)

    async def aclear_override(self, user_id: str, chat_id: str, role: str) -> None:
        """Async wrapper for :meth:`clear_override`."""
        logger.debug(f"{user_id = }\n{chat_id = }\n{role = }")
        await asyncio.to_thread(self.clear_override, user_id, chat_id, role)

    # ------------------------------------------------------------------
    # Model overrides (stored in chat_sessions.overrides JSON blob)
    # ------------------------------------------------------------------

    def get_overrides(self, user_id: str, chat_id: str) -> dict[str, dict[str, Any]]:
        """Return per-role model overrides keyed by role.

        Returns ``{"rag": {"model": "...", "provider": "..."}, ...}``
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
        result = self._json_loads(row["overrides"] if row else None)
        logger.debug("get_overrides(%s, %s): %d role(s)", user_id, chat_id, len(result))
        return result

    def set_override(
        self,
        user_id: str,
        chat_id: str,
        role: str,
        config: dict[str, Any],
    ) -> None:
        """Set or replace model overrides for a given role."""
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            current = self._json_loads(row["overrides"]) if row else {}
            current[role] = config
            self._conn.execute(
                "UPDATE chat_sessions SET overrides = ?, updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (self._json_dumps(current), self._now(), user_id, chat_id),
            )
            self._conn.commit()
        logger.debug(
            "set_override(%s, %s, role=%s, model=%s)",
            user_id,
            chat_id,
            role,
            config.get("model", "?"),
        )

    def clear_overrides(self, user_id: str, chat_id: str) -> None:
        """Remove all model overrides for a chat."""
        with self._lock:
            self._conn.execute(
                "UPDATE chat_sessions SET overrides = '{}', updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (self._now(), user_id, chat_id),
            )
            self._conn.commit()
        logger.debug("clear_overrides(%s, %s)", user_id, chat_id)

    def clear_override(self, user_id: str, chat_id: str, role: str) -> None:
        """Remove the model override for a single role in a chat."""
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM chat_sessions WHERE user_id = ? AND chat_id = ?",
                (user_id, chat_id),
            ).fetchone()
            current = self._json_loads(row["overrides"]) if row else {}
            current.pop(role, None)
            self._conn.execute(
                "UPDATE chat_sessions SET overrides = ?, updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (self._json_dumps(current), self._now(), user_id, chat_id),
            )
            self._conn.commit()
        logger.debug("clear_override(%s, %s, role=%s)", user_id, chat_id, role)

    def all_chat_overrides(self) -> list[dict[str, Any]]:
        """Return every chat that has (parsed) overrides.

        Each entry is ``{user_id, chat_id, overrides}``.  Used by the
        startup migration that moves legacy per-chat ``api_key`` values
        into the provider credential store.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT user_id, chat_id, overrides FROM chat_sessions"
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            overrides = self._json_loads(r["overrides"])
            if overrides:
                result.append(
                    {
                        "user_id": r["user_id"],
                        "chat_id": r["chat_id"],
                        "overrides": overrides,
                    }
                )
        logger.debug("all_chat_overrides(): %d chat(s) with overrides", len(result))
        return result

    # ------------------------------------------------------------------
    # Per-user default model overrides (session_overrides.overrides)
    # ------------------------------------------------------------------

    def get_session_overrides(self, user_id: str) -> dict[str, dict[str, Any]]:
        """Return per-role default model overrides for *user_id*.

        These are the user's "last used" defaults, applied to every chat
        below any per-chat overrides.  Returns
        ``{"rag": {"model": "...", "provider": "..."}, ...}``.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM session_overrides WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        result = self._json_loads(row["overrides"] if row else None)
        logger.debug("get_session_overrides(%s): %d role(s)", user_id, len(result))
        return result

    def set_session_override(
        self,
        user_id: str,
        role: str,
        config: dict[str, Any],
    ) -> None:
        """Set or replace the per-user default override for a given role."""
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM session_overrides WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            current = self._json_loads(row["overrides"]) if row else {}
            current[role] = config
            self._conn.execute(
                "INSERT INTO session_overrides (user_id, overrides) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET overrides = excluded.overrides",
                (user_id, self._json_dumps(current)),
            )
            self._conn.commit()
        logger.debug(
            "set_session_override(%s, role=%s, model=%s)",
            user_id,
            role,
            config.get("model", "?"),
        )

    def clear_session_override(self, user_id: str, role: str) -> None:
        """Remove the per-user default override for a single role."""
        with self._lock:
            row = self._conn.execute(
                "SELECT overrides FROM session_overrides WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            current = self._json_loads(row["overrides"]) if row else {}
            current.pop(role, None)
            self._conn.execute(
                "INSERT INTO session_overrides (user_id, overrides) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET overrides = excluded.overrides",
                (user_id, self._json_dumps(current)),
            )
            self._conn.commit()
        logger.debug("clear_session_override(%s, role=%s)", user_id, role)

    def clear_session_overrides(self, user_id: str) -> None:
        """Remove all per-user default overrides for *user_id*."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM session_overrides WHERE user_id = ?", (user_id,)
            )
            self._conn.commit()
        logger.debug("clear_session_overrides(%s)", user_id)

    # ------------------------------------------------------------------
    # API credentials (user_credentials; provider + optional endpoint)
    # ------------------------------------------------------------------

    def _purge_expired_credentials_locked(self) -> int:
        """Delete credentials unused past the TTL (caller holds the lock)."""
        if self._credential_ttl_seconds <= 0:
            return 0
        cutoff = self._now() - self._credential_ttl_seconds
        cur = self._conn.execute(
            "DELETE FROM user_credentials WHERE last_used_at < ?", (cutoff,)
        )
        removed = int(cur.rowcount or 0)
        if removed:
            self._conn.commit()
        return removed

    def _maybe_purge_expired_credentials_locked(self) -> None:
        """Opportunistic TTL purge, at most once per interval."""
        now = self._now()
        if now - self._last_credential_purge < CREDENTIAL_PURGE_INTERVAL_SECONDS:
            return
        self._last_credential_purge = now
        removed = self._purge_expired_credentials_locked()
        if removed:
            logger.info("Purged %d unused credential(s) past TTL", removed)

    def purge_expired_credentials(self) -> int:
        """Delete credentials unused for longer than the configured TTL.

        Called at startup and (opportunistically) on credential access, so
        short-lived processes still clean up without a background task.  A
        non-positive TTL disables expiry.  Returns the number of rows
        removed.
        """
        with self._lock:
            self._last_credential_purge = self._now()
            removed = self._purge_expired_credentials_locked()
        if removed:
            logger.info("Purged %d unused credential(s) past TTL", removed)
        return removed

    def get_credential(
        self, user_id: str, provider: str, endpoint: str = ""
    ) -> str | None:
        """Return the stored secret for a provider(+endpoint), or ``None``."""
        with self._lock:
            self._maybe_purge_expired_credentials_locked()
            row = self._conn.execute(
                "SELECT secret FROM user_credentials "
                "WHERE user_id = ? AND provider = ? AND endpoint = ?",
                (user_id, provider, endpoint or ""),
            ).fetchone()
        secret = row["secret"] if row else None
        logger.debug(
            "get_credential(%s, %s, %s): %s",
            user_id,
            provider,
            endpoint or "",
            "found" if secret else "none",
        )
        return secret

    def list_credentials(self, user_id: str) -> list[dict[str, Any]]:
        """Return credentials for *user_id* with timestamps.

        Each entry is ``{provider, endpoint, secret, created_at,
        last_used_at}``.  Callers must mask ``secret`` before returning it
        to a client.
        """
        with self._lock:
            self._maybe_purge_expired_credentials_locked()
            rows = self._conn.execute(
                "SELECT provider, endpoint, secret, created_at, last_used_at "
                "FROM user_credentials "
                "WHERE user_id = ? ORDER BY provider, endpoint",
                (user_id,),
            ).fetchall()
        result = [dict(r) for r in rows]
        logger.debug("list_credentials(%s): %d", user_id, len(result))
        return result

    def set_credential(
        self, user_id: str, provider: str, endpoint: str, secret: str
    ) -> None:
        """Store (or replace) the secret for a provider(+endpoint).

        Records ``created_at``/``last_used_at`` so the unused-key TTL can
        apply.  The secret is never logged.
        """
        now = self._now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_credentials "
                "(user_id, provider, endpoint, secret, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id, provider, endpoint) "
                "DO UPDATE SET secret = excluded.secret, "
                "last_used_at = excluded.last_used_at",
                (user_id, provider, endpoint or "", secret, now, now),
            )
            self._conn.commit()
            self._maybe_purge_expired_credentials_locked()
        logger.debug("set_credential(%s, %s, %s)", user_id, provider, endpoint or "")

    def touch_credential(
        self,
        user_id: str,
        provider: str,
        endpoint: str = "",
        min_interval_seconds: float = CREDENTIAL_TOUCH_INTERVAL_SECONDS,
    ) -> None:
        """Mark a stored credential as used now (throttled).

        Bumps ``last_used_at`` so the TTL measures *unused* time.  Writes
        are skipped while the previous bump is younger than
        *min_interval_seconds* to avoid write amplification on hot paths.
        """
        now = self._now()
        with self._lock:
            row = self._conn.execute(
                "SELECT last_used_at FROM user_credentials "
                "WHERE user_id = ? AND provider = ? AND endpoint = ?",
                (user_id, provider, endpoint or ""),
            ).fetchone()
            if row is None:
                return
            if now - float(row["last_used_at"] or 0) < min_interval_seconds:
                return
            self._conn.execute(
                "UPDATE user_credentials SET last_used_at = ? "
                "WHERE user_id = ? AND provider = ? AND endpoint = ?",
                (now, user_id, provider, endpoint or ""),
            )
            self._conn.commit()
            self._maybe_purge_expired_credentials_locked()
        logger.debug("touch_credential(%s, %s, %s)", user_id, provider, endpoint or "")

    def clear_credential(self, user_id: str, provider: str, endpoint: str = "") -> None:
        """Remove the stored secret for a provider(+endpoint)."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM user_credentials "
                "WHERE user_id = ? AND provider = ? AND endpoint = ?",
                (user_id, provider, endpoint or ""),
            )
            self._conn.commit()
        logger.debug("clear_credential(%s, %s, %s)", user_id, provider, endpoint or "")

    def clear_credentials(self, user_id: str) -> None:
        """Remove all stored credentials for *user_id*."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM user_credentials WHERE user_id = ?", (user_id,)
            )
            self._conn.commit()
        logger.debug("clear_credentials(%s)", user_id)

    # ------------------------------------------------------------------
    # Messages (curated Q&A for frontend display)
    # ------------------------------------------------------------------

    def get_messages(self, user_id: str, chat_id: str) -> list[dict[str, Any]]:
        """Return all messages for a chat, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, role, content, metadata, created_at "
                "FROM messages "
                "WHERE user_id = ? AND chat_id = ? "
                "ORDER BY created_at ASC, id ASC",
                (user_id, chat_id),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            m = dict(r)
            m["metadata"] = self._json_loads(m["metadata"])
            result.append(m)
        logger.debug(
            "get_messages(%s, %s): %d message(s)", user_id, chat_id, len(result)
        )
        return result

    def add_message(
        self,
        user_id: str,
        chat_id: str,
        role: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Append a single message to a chat's history."""
        meta_raw = self._json_dumps(metadata or {})
        now = self._now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO messages (user_id, chat_id, role, content, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, chat_id, role, content, meta_raw, now),
            )
            self._conn.execute(
                "UPDATE chat_sessions SET updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (now, user_id, chat_id),
            )
            self._conn.commit()
        logger.debug(
            "add_message(%s, %s, role=%s, content_len=%d)",
            user_id,
            chat_id,
            role,
            len(content),
        )

    def add_messages(
        self, user_id: str, chat_id: str, messages: Sequence[dict[str, Any]]
    ) -> None:
        """Append multiple messages atomically.

        Each dict must have ``role`` and ``content`` keys, and may have
        an optional ``metadata`` key.
        """
        now = self._now()
        batch = [
            (
                user_id,
                chat_id,
                m["role"],
                m["content"],
                self._json_dumps(m.get("metadata", {})),
                now,
            )
            for m in messages
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO messages (user_id, chat_id, role, content, metadata, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            self._conn.execute(
                "UPDATE chat_sessions SET updated_at = ? "
                "WHERE user_id = ? AND chat_id = ?",
                (now, user_id, chat_id),
            )
            self._conn.commit()
        logger.debug(
            "add_messages(%s, %s): %d message(s)", user_id, chat_id, len(batch)
        )

    def add_chat_events(
        self, user_id: str, chat_id: str, events: Sequence[dict[str, Any]]
    ) -> None:
        """Append UI events to a chat atomically, preserving insertion order.

        Each event is stored whole (its JSON) so the frontend can replay it
        through the shared reducer; ``type`` is stored alongside for optional
        filtering.  A ``created_at`` timestamp is stamped per batch.
        """
        if not events:
            return
        now = self._now()
        batch = [
            (
                user_id,
                chat_id,
                str(event.get("type", "")),
                self._json_dumps(event),
                now,
            )
            for event in events
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO chat_events (user_id, chat_id, type, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                batch,
            )
            self._conn.commit()
        logger.debug(
            "add_chat_events(%s, %s): %d event(s)", user_id, chat_id, len(batch)
        )

    def get_chat_events(self, user_id: str, chat_id: str) -> list[dict[str, Any]]:
        """Return a chat's stored UI events, oldest first."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM chat_events "
                "WHERE user_id = ? AND chat_id = ? "
                "ORDER BY id ASC",
                (user_id, chat_id),
            ).fetchall()
        result = [self._json_loads(r["payload"]) for r in rows]
        logger.debug(
            "get_chat_events(%s, %s): %d event(s)", user_id, chat_id, len(result)
        )
        return result

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Close the underlying SQLite connection."""
        self._conn.close()
        logger.debug("SessionStore closed (%s)", self._path)
