#!/usr/bin/env python3
"""
Agent tool-access-level selector (ADR-0037).

This module provides the *agent-specific* access-level UI that slots into the
shared status pane via :attr:`PageContext.status_extras` (ADR-0031, ADR-0032):
a request selector (full / read_only) that writes the next query's
``access_level`` request into ``PageContext.query_extra``; the *effective*
level streamed back as a ``context`` event (the checkpointed graph state --
never the raw request) seeds the selector.

File: klea_agent/ui/web/access_ui.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

from klea_utils.ui.state import chats, resolve_chat_choice
from klea_utils.ui.web.nicegui.components.choice import choice_buttons
from klea_utils.ui.web.nicegui.components.context import PageContext, is_shared_mode

logger = logging.getLogger(__name__)

# Tool access-level options: value -> (display label, tooltip)
ACCESS_LEVELS: dict[str, tuple[str, str]] = {
    "full": ("Full", "All tools, including destructive ones"),
    "read_only": ("Read-only", "Only explicitly read-only, non-destructive tools"),
}

#: Fallback level when neither the chat nor the hydrated context declares one.
DEFAULT_ACCESS_LEVEL = "full"


def attach_access_ui(ctx: PageContext) -> None:
    """Register the per-chat access-level selector as a status-pane slot.

    Must be called before :func:`klea_utils.ui.web.nicegui.components.status_pane.attach_status_pane`
    (the pane renders its slots at attach time and on every refresh).

    Access is a per-chat property: the buttons write the request into
    ``ctx.query_extra["access_level"]`` (carried by the next query) and
    an ``access_pref`` on the frontend chat state.  ``query_extra`` is
    page-session scoped, so it only counts as a pending request before a
    chat exists (letting the user pick a level for the first message);
    once a chat exists that chat's preference and hydrated ``context``
    win, so switching chats restores each chat's own level.

    :param ctx: The shared page context.
    """
    if is_shared_mode():
        ctx.query_extra["access_level"] = "read_only"

        def _pin_access_pref(chat: dict) -> None:
            """Keep a shared chat pinned to read-only tool access."""
            chat["access_pref"] = "read_only"

        ctx.chat_created_hooks.append(_pin_access_pref)
        ctx.context_hooks.append(_pin_access_pref)
        return
    level_keys = list(ACCESS_LEVELS)

    def _set_access(level: str) -> None:
        """Persist the user's request and refresh the pane."""
        if level not in level_keys:
            logger.warning("Ignoring unknown access level request: %s", level)
            return
        ctx.query_extra["access_level"] = level
        current_chat = chats.get(f"{ctx.user_id}:{ctx.chat_id}")
        if current_chat:
            current_chat["access_pref"] = level
        ctx.refresh_status_pane()
        logger.debug("user=%s requested access_level=%s", ctx.user_id, level)

    def _render() -> None:
        """Render the selector row, tracking this chat's effective level.

        The selector mirrors the *request* (restored across reloads from
        the hydrated ``context``, which carries the checkpointed level).
        Before a chat exists the pending ``query_extra`` selection is
        used; after that the per-chat state decides, so each chat keeps
        its own level.
        """
        current_chat = chats.get(f"{ctx.user_id}:{ctx.chat_id}") or {}
        context = current_chat.get("context", {})
        # ``query_extra`` is page-session scoped, so ``resolve_chat_choice``
        # only lets it win before a chat exists; afterwards this chat's
        # preference/context decide, keeping each chat's level independent.
        requested = resolve_chat_choice(
            current_chat,
            ctx.query_extra.get("access_level"),
            current_chat.get("access_pref"),
            context.get("access_level"),
            ACCESS_LEVELS,
            DEFAULT_ACCESS_LEVEL,
        )

        # Only sync once a chat exists: before that an empty query_extra must
        # stay empty so a default is not seeded (which ``_adopt_pending`` would
        # then stamp as a real per-chat preference).
        if current_chat and ctx.query_extra.get("access_level") != requested:
            ctx.query_extra["access_level"] = requested
            logger.debug(
                "user=%s chat=%s sync query_extra access_level=%s",
                ctx.user_id,
                ctx.chat_id,
                requested,
            )

        choice_buttons(
            "Access:",
            {value: label for value, (label, _tip) in ACCESS_LEVELS.items()},
            requested,
            _set_access,
            colors={"full": "red-5", "read_only": "green-5"},
            tooltips={value: tip for value, (_label, tip) in ACCESS_LEVELS.items()},
        )

    def _adopt_pending(chat: dict) -> None:
        """Carry a level chosen before this chat existed onto the new chat."""
        pending = ctx.query_extra.get("access_level")
        if pending in ACCESS_LEVELS and not chat.get("access_pref"):
            chat["access_pref"] = pending
            logger.debug("adopted pending access_level=%s for new chat", pending)

    def _sync_from_context(chat: dict) -> None:
        """Reconcile this chat's preference with the checkpointed level.

        A ``/access`` graph command changes the checkpointed state, which is
        streamed back as a ``context`` event; without this the stale
        ``access_pref`` (which ``resolve_chat_choice`` prefers over the
        context) would keep the selector on the old level.
        """
        level = (chat.get("context") or {}).get("access_level")
        if level in ACCESS_LEVELS:
            chat["access_pref"] = level
            logger.debug("synced access_pref=%s from context", level)

    ctx.status_extras.append(_render)
    ctx.chat_created_hooks.append(_adopt_pending)
    ctx.context_hooks.append(_sync_from_context)
