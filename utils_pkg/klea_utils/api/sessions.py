#!/usr/bin/env python3
"""
Chat session CRUD endpoints.

NOTE: *user_id* is currently a browser-generated UUID taken from
the URL path.  For multi-user deployments this must be replaced with
an authenticated identity (JWT / OAuth) extracted from the request
context — otherwise any user can delete or rename another user's chats
by modifying the ``user_id`` in the URL.

File: klea_utils/api/sessions.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import logging
import time
from typing import Annotated

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from klea_utils.api.chat_common import _active_runs, cancel_run, thread_id_for
from klea_utils.api.sessions_db import SessionStore
from klea_utils.graph.base import BaseLangGraph, vacuum_checkpointer

logger = logging.getLogger(__name__)

_PRESENCE_TTL_SECONDS = 30.0


class ChatPresenceRegistry:
    """Track which client currently has each chat thread open."""

    def __init__(self, ttl: float = _PRESENCE_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._holders: dict[str, dict[str, float]] = {}

    def _prune(self, thread_id: str, now: float | None = None) -> dict[str, float]:
        now = time.monotonic() if now is None else now
        holders = self._holders.get(thread_id)
        if not holders:
            return {}
        expired = [cid for cid, ts in holders.items() if now - ts > self._ttl]
        for cid in expired:
            holders.pop(cid, None)
        if not holders:
            self._holders.pop(thread_id, None)
            return {}
        return holders

    def touch(self, thread_id: str, client_id: str) -> None:
        if not client_id:
            return
        now = time.monotonic()
        for other_thread, holders in list(self._holders.items()):
            if other_thread != thread_id:
                holders.pop(client_id, None)
                if not holders:
                    self._holders.pop(other_thread, None)
        self._prune(thread_id, now)
        self._holders.setdefault(thread_id, {})[client_id] = now

    def release(self, thread_id: str, client_id: str) -> None:
        if not client_id:
            return
        holders = self._prune(thread_id)
        holders.pop(client_id, None)
        if not holders:
            self._holders.pop(thread_id, None)

    def release_client(self, client_id: str) -> None:
        if not client_id:
            return
        for thread_id in list(self._holders):
            holders = self._prune(thread_id)
            if not holders:
                continue
            holders.pop(client_id, None)
            if not holders:
                self._holders.pop(thread_id, None)

    def is_open_elsewhere(self, thread_id: str, client_id: str = "") -> bool:
        holders = self._prune(thread_id)
        if not holders:
            return False
        if not client_id:
            return True
        return any(cid != client_id for cid in holders)

    def clear_thread(self, thread_id: str) -> None:
        self._holders.pop(thread_id, None)

    def clear_threads(self, thread_ids: list[str]) -> None:
        for thread_id in thread_ids:
            self._holders.pop(thread_id, None)


def _chat_presence(request: Request) -> ChatPresenceRegistry:
    """Return the app-wide chat presence registry, creating it lazily."""
    registry = getattr(request.app.state, "chat_presence", None)
    if registry is None:
        registry = ChatPresenceRegistry()
        request.app.state.chat_presence = registry
    return registry


def _client_id(request: Request) -> str:
    """Return the requesting client's presence id, or ``""``."""
    return request.headers.get("x-klea-client-id", "").strip()


class CreateChatPayload(BaseModel):
    chat_id: str = Field(..., pattern=r"^[^:]+$")
    title: str = ""


class UpdateChatPayload(BaseModel):
    title: str


class PresencePayload(BaseModel):
    chat_id: str = Field(..., pattern=r"^[^:]+$")


def create_sessions_router() -> APIRouter:
    """Create an APIRouter for chat session CRUD.

    Endpoints:

    ``GET /chat/{user_id}``
        List all chats for the user.

    ``POST /chat/{user_id}``
        Create a new chat.  Title is auto-generated from *coolname* if
        not provided.

    ``PATCH /chat/{user_id}/{chat_id}``
        Update a chat's metadata (title).

    ``DELETE /chat/{user_id}/{chat_id}``
        Remove a chat, its messages, and its LangGraph checkpoint history.

    ``DELETE /chat/{user_id}``
        Remove all chats, messages, and checkpoints for the user.
    """
    router = APIRouter(prefix="/chat", tags=["sessions"])

    @router.get("/{user_id}")
    async def list_chats(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")], request: Request
    ):
        store: SessionStore = request.app.state.chat_sessions
        registry = _active_runs(request)
        presence = _chat_presence(request)
        client_id = _client_id(request)
        chats = store.list_chats(user_id)
        for chat in chats:
            thread_id = thread_id_for(user_id, chat["chat_id"])
            chat["active"] = bool(registry.is_active(thread_id))
            chat["open_elsewhere"] = presence.is_open_elsewhere(thread_id, client_id)
        logger.debug("list_chats(%s): %d chat(s)", user_id, len(chats))
        return chats

    @router.post("/{user_id}")
    async def create_chat(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")],
        payload: CreateChatPayload,
        request: Request,
    ):
        store: SessionStore = request.app.state.chat_sessions
        title = payload.title or ""
        store.create_chat(user_id, payload.chat_id, title)
        chat = store.get_chat(user_id, payload.chat_id)
        if chat is None:
            logger.error(
                "create_chat(%s, %s): store returned None after insert",
                user_id,
                payload.chat_id,
            )
            raise HTTPException(status_code=500, detail="Failed to create chat")
        logger.debug(
            "create_chat(%s, %s, title=%r): OK", user_id, payload.chat_id, title
        )
        return chat

    @router.put("/{user_id}/presence")
    async def register_presence(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")],
        payload: PresencePayload,
        request: Request,
    ):
        client_id = _client_id(request)
        if client_id:
            _chat_presence(request).touch(
                thread_id_for(user_id, payload.chat_id), client_id
            )
        return {"status": "ok"}

    @router.delete("/{user_id}/presence")
    async def release_presence(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")],
        request: Request,
    ):
        client_id = _client_id(request)
        if client_id:
            _chat_presence(request).release_client(client_id)
        return {"status": "ok"}

    @router.patch("/{user_id}/{chat_id}")
    async def update_chat(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")],
        chat_id: Annotated[str, Field(pattern=r"^[^:]+$")],
        payload: UpdateChatPayload,
        request: Request,
    ):
        store: SessionStore = request.app.state.chat_sessions
        if not store.get_chat(user_id, chat_id):
            logger.warning("update_chat(%s, %s): chat not found", user_id, chat_id)
            raise HTTPException(status_code=404, detail="Chat not found")
        if not store.rename_chat(user_id, chat_id, payload.title):
            logger.warning(
                "update_chat(%s, %s): rename affected no rows", user_id, chat_id
            )
            raise HTTPException(status_code=404, detail="Chat not found")
        logger.debug(
            "update_chat(%s, %s, title=%r): OK", user_id, chat_id, payload.title
        )
        return store.get_chat(user_id, chat_id)

    @router.delete("/{user_id}/{chat_id}")
    async def delete_chat(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")],
        chat_id: Annotated[str, Field(pattern=r"^[^:]+$")],
        request: Request,
    ):
        store: SessionStore = request.app.state.chat_sessions
        graph: BaseLangGraph = request.app.state.graph
        if not await store.aget_chat(user_id, chat_id):
            logger.warning("delete_chat(%s, %s): chat not found", user_id, chat_id)
            raise HTTPException(status_code=404, detail="Chat not found")
        # Refuse deletion while a run is active for this chat's thread: a
        # delete would otherwise cancel and purge mid-flight.
        registry = _active_runs(request)
        if registry.is_active(thread_id_for(user_id, chat_id)):
            logger.warning(
                "delete_chat(%s, %s): refusing delete, run is active",
                user_id,
                chat_id,
            )
            raise HTTPException(
                status_code=409,
                detail="Chat has an active run; stop it before deleting.",
            )
        client_id = _client_id(request)
        if _chat_presence(request).is_open_elsewhere(
            thread_id_for(user_id, chat_id), client_id
        ):
            logger.warning(
                "delete_chat(%s, %s): refusing delete, chat open in another session",
                user_id,
                chat_id,
            )
            raise HTTPException(
                status_code=409,
                detail="Chat is open in another session; close it there before deleting.",
            )
        # Stop any active run for this thread before purging, so a finishing
        # run cannot write a fresh checkpoint after the purge.
        cancel_run(request, user_id, chat_id)
        # Purge the chat's LangGraph checkpoint history too (otherwise the
        # append-only checkpoint DB keeps growing with every deleted chat).
        if graph.checkpointer:
            await graph.checkpointer.adelete_thread(thread_id_for(user_id, chat_id))
            await vacuum_checkpointer(graph.checkpointer)
        # Close any pooled MCP sessions bound to this chat thread so a deleted
        # chat does not leave live client sessions behind.
        try:
            await request.app.state.mcp_session_pool.aclose(
                thread_id_for(user_id, chat_id)
            )
        except Exception:
            logger.warning(
                "delete_chat(%s, %s): failed to close MCP session pool entries",
                user_id,
                chat_id,
                exc_info=True,
            )
        await store.adelete_chat(user_id, chat_id)
        _chat_presence(request).clear_thread(thread_id_for(user_id, chat_id))
        logger.debug("delete_chat(%s, %s): OK", user_id, chat_id)
        return {"status": "ok", "chat_id": chat_id}

    @router.delete("/{user_id}")
    async def delete_user(
        user_id: Annotated[str, Field(pattern=r"^[^:]*$")], request: Request
    ):
        store: SessionStore = request.app.state.chat_sessions
        graph: BaseLangGraph = request.app.state.graph

        # Purge LangGraph checkpoints for every chat thread.
        chats = await store.alist_chats(user_id)
        thread_ids = [thread_id_for(user_id, chat["chat_id"]) for chat in chats]
        _chat_presence(request).clear_threads(thread_ids)
        if graph.checkpointer and thread_ids:
            # The checkpointer's aiosqlite connection serialises internally, so
            # batching these deletes reduces round-trip overhead rather than
            # adding real parallelism.
            results = await asyncio.gather(
                *(graph.checkpointer.adelete_thread(t) for t in thread_ids),
                return_exceptions=True,
            )
            for thread_id, result in zip(thread_ids, results):
                if isinstance(result, BaseException):
                    logger.warning(
                        "delete_user(%s): failed to purge checkpoints for thread %s",
                        user_id,
                        thread_id,
                        exc_info=result,
                    )
            await vacuum_checkpointer(graph.checkpointer)
        removed = len(thread_ids)

        # Purge sessions + messages.
        await store.adelete_user_chats(user_id)
        logger.debug("delete_user(%s): removed %d chat(s)", user_id, removed)
        return {"status": "ok", "user_id": user_id, "removed": removed}

    return router
