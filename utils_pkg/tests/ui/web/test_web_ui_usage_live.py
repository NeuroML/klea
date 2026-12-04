#!/usr/bin/env python3
"""Regression tests: a live ``usage`` event fills the web per-model rows.

``token_usage_by_model`` used to be hydration-only, so a running chat showed
the flat total but no per-model breakdown until the page was reloaded.  These
tests drive a real live ``usage`` event through the shared reducer (the state
update the NiceGUI stream loop applies via ``apply_stream_event``) and assert
the status pane renders the per-model group from that event alone -- no
``GET /context`` hydration involved.

File: tests/ui/web/test_web_ui_usage_live.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from klea_utils.ui.state import (
    chats,
    ensure_chat,
    format_token_usage_compact,
    format_token_usage_lines,
)
from klea_utils.ui.stream_events import apply_stream_event
from nicegui import ui

#: The four counters a ``usage`` event (and its per-model delta) carries.
_TOTALS = {
    "input_tokens": 10,
    "output_tokens": 5,
    "total_tokens": 15,
    "cached_tokens": 2,
}


def _usage_event(by_model=None, node="Planner", **details):
    """Build a ``usage`` event shaped exactly like the node's payload."""
    payload = dict(_TOTALS)
    payload.update(details)
    if by_model is not None:
        payload["by_model"] = by_model
    return {"type": "usage", "node": node, "data": {"details": payload}}


def _labels(utils_user) -> set[str]:
    """Return every rendered ``ui.label`` text on the page."""
    return {getattr(label, "text", "") for label in utils_user.find(ui.label).elements}


def _assert_no_per_model_hydration(fake_backend) -> None:
    """Assert the fake backend offers no per-model projection to hydrate."""
    body = getattr(fake_backend, "chat_context", {}) or {}
    assert "usage_by_model" not in body
    assert "usage" not in body


async def test_live_usage_event_renders_per_model_rows(fake_backend, utils_user):
    """A live usage event alone produces the per-model group (no reload)."""
    from klea_utils.ui.state import DEFAULT_EFFORT_LABEL

    _assert_no_per_model_hydration(fake_backend)
    chat = ensure_chat("u", "")
    try:
        event = _usage_event(by_model={"openai:gpt-4o": dict(_TOTALS)})
        assert apply_stream_event(chat, event) == "usage"
        # The reducer is the only source of the breakdown here.
        assert chat["token_usage_by_model"] == {"openai:gpt-4o": dict(_TOTALS)}

        await utils_user.open("/")
        labels = _labels(utils_user)

        # The total line heads the group; the provider, model and its usage
        # rows sit in the body, exactly as the hydrated path renders them.
        assert format_token_usage_compact(chat["token_usage"]) in labels
        assert "openai" in labels
        assert "gpt-4o" in labels
        # The ledger key carries no ``#variant``, so its usage lands in the
        # ``(default)`` reasoning-effort row beneath the model row.
        assert DEFAULT_EFFORT_LABEL in labels
        in_line, out_line = format_token_usage_lines(
            chat["token_usage_by_model"]["openai:gpt-4o"]
        )
        assert in_line in labels
        assert out_line in labels
    finally:
        chats.pop("u:", None)


async def test_live_usage_event_without_per_model_stays_total_only(
    fake_backend, utils_user
):
    """An event without per-model data leaves the pane on the total line."""
    _assert_no_per_model_hydration(fake_backend)
    chat = ensure_chat("u", "")
    try:
        assert apply_stream_event(chat, _usage_event()) == "usage"
        assert "token_usage_by_model" not in chat

        await utils_user.open("/")
        labels = _labels(utils_user)

        assert format_token_usage_compact(chat["token_usage"]) in labels
        # No per-model rows are rendered in the total-only fallback.
        in_line, out_line = format_token_usage_lines(chat["token_usage"])
        assert in_line not in labels
        assert out_line not in labels
    finally:
        chats.pop("u:", None)
