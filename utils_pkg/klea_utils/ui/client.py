#!/usr/bin/env python3
"""
Server API client shared by the Klea frontends.

Thin httpx wrappers over the backend's session / model / credential /
command endpoints, used by the web (NiceGUI) and terminal (Textual) clients.
All functions accept the *server_url* as their first argument so the
caller can point them at any running Klea backend without shared state.

File: klea_utils/ui/client.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import httpx

from klea_utils.ui.state import ChatData, MessageData, chats, ensure_chat
from klea_utils.ui.stream_events import replay_chat_events

logger = logging.getLogger(__name__)

#: Header carrying the per-client identity used for chat presence.
CLIENT_ID_HEADER = "X-Klea-Client-Id"


def new_client_id() -> str:
    """Return a fresh per-client identity for presence tracking."""
    return uuid.uuid4().hex


def _client_headers(client_id: str) -> dict[str, str]:
    """Return request headers carrying *client_id* when it is non-empty."""
    return {CLIENT_ID_HEADER: client_id} if client_id else {}


async def fetch_commands(server_url: str) -> list[dict[str, Any]]:
    """Fetch the server-side session-command catalogue (ADR-0047).

    :param server_url: Base URL of the backend API server.
    :returns: The command metadata dicts, or ``[]`` on failure.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{server_url}/commands")
            if resp.status_code == 200:
                return resp.json().get("commands", [])
            logger.warning("GET /commands status=%d", resp.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to fetch commands: %s", e)
    return []


async def fetch_chat_context(
    server_url: str, user_id: str, chat_id: str
) -> dict[str, Any]:
    """Fetch a chat's session context and pending interrupt (ADR-0032/0046).

    Calls ``GET /chat/{user_id}/{chat_id}/context`` and returns the body
    (``{"context": {...}, "pending_interrupt": {...}, "usage": {...}}``), so a
    frontend can restore a chat's context, token totals, and re-present a
    paused HITL ask on load/switch.

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param chat_id: Chat conversation identifier.
    :returns: The context body, or ``{}`` on failure.
    """
    url = f"{server_url}/chat/{user_id}/{chat_id}/context"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.json()
            logger.warning("GET %s status=%d", url, resp.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to fetch chat context: %s", e)
    return {}


async def register_chat_presence(
    server_url: str, user_id: str, chat_id: str, client_id: str
) -> bool:
    """Register that *client_id* currently has *chat_id* open.

    The same ``PUT`` also acts as the heartbeat (a repeated call refreshes
    the server-side presence TTL).
    """
    if not client_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.put(
                f"{server_url}/chat/{user_id}/presence",
                json={"chat_id": chat_id},
                headers=_client_headers(client_id),
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to register chat presence: %s", e)
        return False


async def heartbeat_chat_presence(
    server_url: str, user_id: str, chat_id: str, client_id: str
) -> bool:
    """Refresh the server-side presence TTL for an open chat."""
    return await register_chat_presence(server_url, user_id, chat_id, client_id)


async def release_chat_presence(server_url: str, user_id: str, client_id: str) -> bool:
    """Release *client_id*'s open-chat presence on the server."""
    if not client_id:
        return False
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(
                f"{server_url}/chat/{user_id}/presence",
                headers=_client_headers(client_id),
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to release chat presence: %s", e)
        return False


async def fetch_chats(
    server_url: str, user_id: str, *, client_id: str = ""
) -> list[dict[str, Any]]:
    """Fetch the user's chats, most recently updated first.

    Calls ``GET /chat/{user_id}`` (the server orders by ``updated_at``
    descending), so the first entry is the "continue" target.

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param client_id: Optional per-client identity for presence flags.
    :returns: The chat metadata dicts, or ``[]`` on failure.
    """
    url = f"{server_url}/chat/{user_id}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url, headers=_client_headers(client_id))
            if resp.status_code == 200:
                return resp.json()
            logger.warning("GET %s status=%d", url, resp.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to fetch chats: %s", e)
    return []


async def fetch_chat_messages(
    server_url: str, user_id: str, chat_id: str
) -> list[dict[str, Any]]:
    """Fetch a chat's persisted messages.

    Calls ``GET /chat/{user_id}/{chat_id}/messages``.

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param chat_id: Chat conversation identifier.
    :returns: The message dicts, or ``[]`` on failure.
    """
    url = f"{server_url}/chat/{user_id}/{chat_id}/messages"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.json()
            logger.warning("GET %s status=%d", url, resp.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to fetch chat messages: %s", e)
    return []


async def fetch_chat_events(
    server_url: str, user_id: str, chat_id: str
) -> list[dict[str, Any]]:
    """Fetch a chat's persisted UI events (inspection/status panes).

    Calls ``GET /chat/{user_id}/{chat_id}/events``; the frontends replay the
    events through the shared reducer to rebuild the panes on load
    (ADR-0032 update).

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param chat_id: Chat conversation identifier.
    :returns: The event dicts, or ``[]`` on failure.
    """
    url = f"{server_url}/chat/{user_id}/{chat_id}/events"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(url)
            if resp.status_code == 200:
                return resp.json()
            logger.warning("GET %s status=%d", url, resp.status_code)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to fetch chat events: %s", e)
    return []


def server_message_to_data(message: Mapping[str, Any]) -> MessageData:
    """Convert a server message row to the frontend ``MessageData`` shape.

    A ``tool`` row is rebuilt from its stored ``metadata`` (``header`` /
    ``mime`` / ``data`` / ``meta`` / ``is_error``) so a reloaded chat renders
    the same blocks as the live stream; other roles map to ``user``/``agent``.

    :param message: A ``GET .../messages`` row (``role``, ``content``,
        ``metadata``, ``created_at``).
    :returns: A message dict for ``ChatData["messages"]``.
    """
    stamp = datetime.fromtimestamp(message["created_at"]).strftime("%X")
    if message.get("role") == "notice":
        meta = message.get("metadata") or {}
        kind = meta.get("kind", "progress")
        if kind == "plan_review":
            # A plan-review row also carries the interrupt it asked about, so a
            # hydrated entry can be matched against the live ask and is not
            # appended twice.
            return {
                "text": message["content"],
                "stamp": stamp,
                "role": "plan",
                "header": meta.get("header", ""),
                "kind": kind,
                "meta": {"kind": kind, "interrupt_id": meta.get("interrupt_id")},
            }
        return {
            "text": message["content"],
            "stamp": stamp,
            # A plan-review row is stored as a notice carrying its section
            # title in ``header`` and ``kind="plan_review"``; map it back to the
            # dedicated ``plan`` transcript role so a reloaded chat renders the
            # same plan entries as the live stream.
            "role": "plan" if kind == "plan_review" else "notice",
            "header": meta.get("header", ""),
            "kind": kind,
        }
    if message.get("role") == "tool":
        meta = message.get("metadata") or {}
        return {
            "text": message["content"],
            "stamp": stamp,
            "role": "tool",
            "header": meta.get("header", ""),
            "mime": meta.get("mime", ""),
            "data": meta.get("data", ""),
            "meta": meta.get("meta", {}),
            "is_error": bool(meta.get("is_error", False)),
        }
    return {
        "text": message["content"],
        "stamp": stamp,
        "role": "user" if message.get("role") == "user" else "agent",
        "header": "",
    }


def _restore_turn_status(chat: ChatData) -> None:
    """Restore a resumable error status for an unanswered user turn.

    Mirrors the TUI hydration rule: a transcript ending in an unanswered user
    turn, with no pending interrupt, is marked resumable so the frontend
    offers Retry after a reload.

    :param chat: The hydrated chat data dict.
    """
    if chat.get("interrupt"):
        return
    status = chat.get("turn_status") or {}
    if status.get("kind") == "awaiting_input":
        return
    messages = chat.get("messages") or []
    last_user = -1
    for index, message in enumerate(messages):
        if message.get("role") == "user":
            last_user = index
    if last_user < 0:
        return
    for message in messages[last_user + 1 :]:
        meta = message.get("meta") or {}
        if meta.get("interrupt_id"):
            return
        if message.get("role") in ("assistant", "agent"):
            kind = str(meta.get("kind") or "")
            if not kind.startswith("tool") and not meta.get("tool_name"):
                return
    chat["turn_status"] = {
        "kind": "error",
        "message": "The previous run did not finish.",
        "resumable": True,
    }
    logger.debug("restored resumable turn status: %s", chat.get("turn_status"))


async def hydrate_chat_history(server_url: str, user_id: str, chat_id: str) -> bool:
    """Fetch one chat's stored messages and UI events into the local state.

    Used for a chat left unloaded by a lazy :func:`hydrate_chats`: the
    ``history_pending`` flag is cleared before the first ``await``, so a
    second call while the first is in flight does nothing (the events are
    replayed once), and restored when a request fails so the next open
    retries instead of showing an empty chat.

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param chat_id: Chat conversation identifier.
    :returns: True when the history was loaded by this call.
    """
    chat = chats.get(f"{user_id}:{chat_id}")
    if chat is None or not chat.pop("history_pending", False):
        return False
    base = f"{server_url}/chat/{user_id}/{chat_id}"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            msg_resp = await client.get(f"{base}/messages")
            evt_resp = await client.get(f"{base}/events")
        msg_resp.raise_for_status()
        evt_resp.raise_for_status()
        messages = msg_resp.json()
        events = evt_resp.json()
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to load history for chat %s: %s", chat_id, e)
        chat["history_pending"] = True
        return False
    chat["messages"] = [server_message_to_data(msg) for msg in messages]
    replay_chat_events(chat, events)
    _restore_turn_status(chat)
    logger.debug(
        "loaded history for chat %s: %d message(s), %d event(s)",
        chat_id,
        len(messages),
        len(events),
    )
    return True


async def hydrate_chats(
    server_url: str,
    user_id: str,
    *,
    lazy: bool = False,
    active_chat_id: str = "",
    client_id: str = "",
) -> None:
    """Fetch all chats and their messages from the server into the local state.

    Populates the in-memory ``chats`` dict with every conversation belonging
    to *user_id*, including the full message history for each chat.

    After this call the frontend can switch between any chat without
    additional server round-trips.  If the server has no data for this
    user yet the local store stays empty.

    With *lazy*, only *active_chat_id* gets its messages and UI events (the
    heavy part); every other chat still gets its title, preview and session
    context (so a pending ask is still flagged in the chat list) and is
    marked ``history_pending`` for :func:`hydrate_chat_history` to load when
    it is opened.  Startup cost then no longer grows with the whole history.

    :param server_url: Base URL of the backend API server.
    :param user_id: Opaque persistent user identifier.
    :param lazy: Load messages and events only for *active_chat_id*.
    :param active_chat_id: The chat the page opens (``""`` for a new chat).
    :param client_id: Optional per-client identity for presence flags.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            logger.debug("GET /chat/%s", user_id)
            resp = await client.get(
                f"{server_url}/chat/{user_id}", headers=_client_headers(client_id)
            )
            logger.debug("status=%d", resp.status_code)
            if resp.status_code == 200:
                chats_from_server = resp.json()
                logger.debug(
                    "server returned %d chat(s): %s",
                    len(chats_from_server),
                    [c.get("chat_id") for c in chats_from_server],
                )
                for chat_data in chats_from_server:
                    chat_id = chat_data["chat_id"]
                    key = f"{user_id}:{chat_id}"
                    ensure_chat(user_id, chat_id)
                    chats[key]["name"] = chat_data.get("title", chat_id)
                    chats[key]["created"] = chat_data.get("created_at", 0)
                    # First user query, from the server session list; shown as
                    # a human-readable hint in the picker / chat-list tooltip.
                    chats[key]["preview"] = chat_data.get("preview") or ""
                    # Active-run flag from the server chat-list endpoint, which
                    # checks the process-wide run registry; preserved so the
                    # web/TUI session dicts can mark a chat running elsewhere.
                    chats[key]["active"] = bool(chat_data.get("active", False))
                    chats[key]["open_elsewhere"] = bool(
                        chat_data.get("open_elsewhere", False)
                    )

                # Fetch messages for every chat returned by the server (with
                # *lazy*, only for the open chat; the rest load when opened).
                for chat_data in chats_from_server:
                    chat_id = chat_data["chat_id"]
                    key = f"{user_id}:{chat_id}"
                    if lazy and chat_id != active_chat_id:
                        current_chat = chats.get(key)
                        # Never re-mark a chat that already holds a transcript
                        # or panes (a repeated hydration), or opening it would
                        # replay its events twice.
                        if (
                            current_chat is not None
                            and not current_chat["messages"]
                            and not current_chat["inspector_entries"]
                        ):
                            current_chat["history_pending"] = True
                    else:
                        logger.debug("GET /chat/%s/%s/messages", user_id, chat_id)
                        msg_resp = await client.get(
                            f"{server_url}/chat/{user_id}/{chat_id}/messages"
                        )
                        if msg_resp.status_code == 200:
                            current_chat = chats.get(key)
                            if current_chat:
                                current_chat["messages"] = [
                                    server_message_to_data(msg)
                                    for msg in msg_resp.json()
                                ]
                        # Stored UI events rebuild the inspection/status panes
                        # (ADR-0032 update); replayed through the shared reducer
                        # so a reloaded chat matches the live session.
                        logger.debug("GET /chat/%s/%s/events", user_id, chat_id)
                        evt_resp = await client.get(
                            f"{server_url}/chat/{user_id}/{chat_id}/events"
                        )
                        if evt_resp.status_code == 200:
                            current_chat = chats.get(key)
                            if current_chat:
                                replay_chat_events(current_chat, evt_resp.json())
                    # Session context (the agent's operating mode etc.,
                    # ADR-0032) is a projection of checkpointed graph state.
                    # Restore it so the selector renders correctly before
                    # the first streamed query, without app-specific knowledge.
                    logger.debug("GET /chat/%s/%s/context", user_id, chat_id)
                    ctx_resp = await client.get(
                        f"{server_url}/chat/{user_id}/{chat_id}/context"
                    )
                    if ctx_resp.status_code == 200:
                        body = ctx_resp.json()
                        context = body.get("context")
                        if context:
                            current_chat = chats.get(key)
                            if current_chat:
                                # setdefault + update mirrors apply_stream_event,
                                # so streamed updates merge over hydrated data.
                                current_chat.setdefault("context", {}).update(context)
                                logger.debug(
                                    "hydrated context for %s: %s", key, context
                                )
                        # The checkpointed cumulative token totals (ADR-0032
                        # update) restore the session total without replaying
                        # the per-node ``usage`` events.
                        usage = body.get("usage")
                        if usage:
                            current_chat = chats.get(key)
                            if current_chat:
                                current_chat["token_usage"] = {
                                    "input_tokens": usage.get("input_tokens", 0),
                                    "output_tokens": usage.get("output_tokens", 0),
                                    "total_tokens": usage.get("total_tokens", 0),
                                    "cached_tokens": usage.get("cached_tokens", 0),
                                }
                        # The per-model breakdown is hydration-only (the live
                        # ``usage`` events carry no model identity); a safe
                        # empty default keeps the pane simple.
                        current_chat = chats.get(key)
                        if current_chat:
                            current_chat["token_usage_by_model"] = (
                                body.get("usage_by_model") or {}
                            )
                        # A paused thread re-presents its HITL ask (ADR-0046),
                        # so a reload renders the form instead of a dead chat.
                        pending = body.get("pending_interrupt")
                        if pending:
                            current_chat = chats.get(key)
                            if current_chat:
                                current_chat["interrupt"] = pending
                                current_chat["turn_status"] = {"kind": "awaiting_input"}
                                logger.debug("hydrated pending interrupt for %s", key)
                    current_chat = chats.get(key)
                    if current_chat:
                        _restore_turn_status(current_chat)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to hydrate chats from server: %s", e)


async def create_chat_on_server(server_url: str, user_id: str, chat_id: str) -> None:
    """POST a new chat to the server so it persists."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{server_url}/chat/{user_id}",
                json={"chat_id": chat_id},
            )
            if resp.status_code == 200:
                chat_data = resp.json()
                ensure_chat(user_id, chat_id)
                chats[f"{user_id}:{chat_id}"]["name"] = chat_data.get("title", chat_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to create chat on server: %s", e)


class DeleteChatResult:
    """Outcome of :func:`delete_chat_on_server`.

    Falsy on any failure, so a caller that only tests success/failure keeps
    working.  ``reason`` reports why a delete was refused so a frontend can
    show the actual cause instead of guessing from cached chat flags:
    ``"active_run"`` / ``"open_elsewhere"`` (the server's 409 refusals),
    ``"refused"`` (another 409) or ``"failed"`` (transport or other error).
    """

    __slots__ = ("deleted", "reason")

    def __init__(self, deleted: bool, reason: str = "") -> None:
        self.deleted = deleted
        self.reason = reason

    def __bool__(self) -> bool:
        return self.deleted

    def __repr__(self) -> str:
        return f"DeleteChatResult(deleted={self.deleted!r}, reason={self.reason!r})"


async def delete_chat_on_server(
    server_url: str, user_id: str, chat_id: str, *, client_id: str = ""
) -> DeleteChatResult:
    """DELETE the chat on the server.

    :param client_id: Optional per-client identity used by the server's
        open-elsewhere presence guard.
    :return: The outcome; truthy when the server accepted the deletion.  A
        409 refusal carries the server's reason (``"active_run"`` or
        ``"open_elsewhere"``) so the caller need not guess from local state.
    """
    logger.debug("DELETE /chat/%s/%s", user_id, chat_id)
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(
                f"{server_url}/chat/{user_id}/{chat_id}",
                headers=_client_headers(client_id),
            )
            logger.debug("status=%d", resp.status_code)
            if 200 <= resp.status_code < 300:
                return DeleteChatResult(True)
            if resp.status_code == 409:
                try:
                    detail = str(resp.json().get("detail", "")).lower()
                except Exception:  # noqa: BLE001
                    detail = ""
                if "active run" in detail:
                    reason = "active_run"
                elif "another session" in detail:
                    reason = "open_elsewhere"
                else:
                    reason = "refused"
                logger.warning(
                    "Server refused to delete chat %s for user %s: %s",
                    chat_id,
                    user_id,
                    resp.text,
                )
            else:
                reason = "failed"
                logger.warning(
                    "Failed to delete chat %s for user %s: HTTP %s",
                    chat_id,
                    user_id,
                    resp.status_code,
                )
            return DeleteChatResult(False, reason)
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to delete chat on server: %s", e)
        return DeleteChatResult(False, "failed")


async def rename_chat_on_server(
    server_url: str, user_id: str, chat_id: str, title: str
) -> bool:
    """PATCH the chat title on the server.

    :return: ``True`` when the server accepted the rename, else ``False``.
    """
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.patch(
                f"{server_url}/chat/{user_id}/{chat_id}",
                json={"title": title},
            )
            if resp.status_code >= 400:
                logger.error(
                    "Failed to rename chat on server: HTTP %s for chat_id=%s",
                    resp.status_code,
                    chat_id,
                )
                return False
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to rename chat on server: %s", e)
        return False
    ensure_chat(user_id, chat_id)["name"] = title
    return True


async def set_model_override(
    server_url: str, user_id: str, chat_id: str, role: str, payload: dict
) -> bool:
    """POST a model override for a chat role."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{server_url}/chat/{user_id}/{chat_id}/models/overrides/{role}",
                json=payload,
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to set model override: %s", e)
        return False


async def clear_model_override(
    server_url: str, user_id: str, chat_id: str, role: str
) -> bool:
    """DELETE the model override for a chat role."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(
                f"{server_url}/chat/{user_id}/{chat_id}/models/overrides/{role}",
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to clear model override: %s", e)
        return False


async def set_session_model_override(
    server_url: str, user_id: str, role: str, payload: dict
) -> bool:
    """POST a per-session default model override for a role."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{server_url}/chat/{user_id}/models/overrides/{role}",
                json=payload,
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to set default model override: %s", e)
        return False


async def clear_session_model_override(
    server_url: str, user_id: str, role: str
) -> bool:
    """DELETE the per-session default model override for a role."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(
                f"{server_url}/chat/{user_id}/models/overrides/{role}",
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to clear default model override: %s", e)
        return False


async def set_credential(
    server_url: str,
    user_id: str,
    provider: str,
    secret: str,
    endpoint: str = "",
) -> bool:
    """PUT a provider credential for the user. The secret is not logged."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.put(
                f"{server_url}/credentials/{user_id}",
                json={
                    "provider": provider,
                    "endpoint": endpoint,
                    "secret": secret,
                },
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to set credential for provider=%s: %s", provider, e)
        return False


async def clear_credential(
    server_url: str, user_id: str, provider: str, endpoint: str = ""
) -> bool:
    """DELETE the stored credential for a provider(+endpoint)."""
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.delete(
                f"{server_url}/credentials/{user_id}/{provider}",
                params={"endpoint": endpoint},
            )
            return resp.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning("Failed to clear credential for provider=%s: %s", provider, e)
        return False
