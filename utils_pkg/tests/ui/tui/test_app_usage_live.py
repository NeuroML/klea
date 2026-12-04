#!/usr/bin/env python3
"""Regression tests: a live ``usage`` event fills the TUI per-model rows.

``token_usage_by_model`` used to be hydration-only, so a running chat showed
the flat total but no per-model breakdown until it was reloaded.  These tests
drive a real live ``usage`` event through the shared reducer (the state update
the TUI stream loop applies via ``apply_stream_event``) and assert the status
panel builds its per-model collapsible from that state alone -- the fake
backend offers no ``usage_by_model`` projection to hydrate from.

File: tests/ui/tui/test_app_usage_live.py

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
from klea_utils.ui.tui.components.selectable import SelectableStatic
from textual.widgets import Collapsible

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


def _assert_no_per_model_hydration(fake_backend) -> None:
    """Assert the fake backend offers no per-model projection to hydrate."""
    body = getattr(fake_backend, "chat_context", {}) or {}
    assert "usage_by_model" not in body
    assert "usage" not in body


async def test_status_panel_usage_rows_distinguish_variant_models(
    fake_backend, make_app
):
    """A base model and its ``#variant`` get distinct usage row ids.

    Both ledger keys share a provider and a short model name, so the panel
    must keep their widget ids unique: before the fix the variant was dropped
    from the row label, both rows slugged to the same id and ``mount_all``
    raised a duplicate-id ``MountError``.
    """
    _assert_no_per_model_hydration(fake_backend)
    by_model = {
        "opencode-go:gpt-5-6-luna": dict(_TOTALS),
        "opencode-go:gpt-5-6-luna#high": dict(_TOTALS),
    }
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        chat = ensure_chat("u", "c-variant")
        assert apply_stream_event(chat, _usage_event(by_model=by_model)) == "usage"
        assert chat["token_usage_by_model"] == by_model

        # Mounting the fixed block must not raise a duplicate-id MountError.
        await app.screen.refresh_status(chat)
        await pilot.pause()

        provider_row = "#status-section-usage-provider-opencode-go"
        assert len(app.screen.query(provider_row)) == 1, provider_row
        # One model row is shared by both ledger keys; each reasoning effort
        # -- the ``(default)`` bucket and the ``#high`` variant -- gets its own
        # row (and its own ``-in`` / ``-out`` usage lines) beneath it.
        model_row = "#status-section-usage-opencode-go-gpt-5-6-luna"
        assert len(app.screen.query(model_row)) == 1, model_row
        for suffix in ("", "-in", "-out"):
            for effort in ("default", "high"):
                selector = (
                    f"#status-section-usage{suffix}-opencode-go-gpt-5-6-luna-{effort}"
                )
                assert len(app.screen.query(selector)) == 1, selector


async def test_status_panel_renders_live_per_model_usage(fake_backend, make_app):
    """A live usage event alone renders the per-model collapsible."""
    from klea_utils.ui.tui.components.status_panel import _section_id

    _assert_no_per_model_hydration(fake_backend)
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        # The event is applied after startup hydration, so the breakdown can
        # only come from the live stream -- not from ``GET /context``.
        chat = ensure_chat("u", "c-live")
        try:
            event = _usage_event(by_model={"openai:gpt-4o": dict(_TOTALS)})
            assert apply_stream_event(chat, event) == "usage"
            assert chat["token_usage_by_model"] == {"openai:gpt-4o": dict(_TOTALS)}

            await app.screen.refresh_status(chat)
            await pilot.pause()

            # The group is a collapsible headed by the compact total line.
            usage = app.screen.query_one("#status-usage", Collapsible)
            assert str(usage.title) == format_token_usage_compact(chat["token_usage"])

            usage.collapsed = False
            await pilot.pause()

            provider, model_name = "openai", "gpt-4o"

            def _row(section: str) -> str:
                widget = usage.query_one(f"#{_section_id(section)}", SelectableStatic)
                return str(widget.render())

            assert provider in _row(f"usage-provider-{provider}")
            assert model_name in _row(f"usage-{provider}-{model_name}")
            # A ledger key without a ``#variant`` lands in the default bucket,
            # which is the reasoning-effort row beneath the model row.
            assert "(default)" in _row(f"usage-{provider}-{model_name}-default")

            in_line, out_line = format_token_usage_lines(
                chat["token_usage_by_model"]["openai:gpt-4o"]
            )
            assert in_line in _row(f"usage-in-{provider}-{model_name}-default")
            assert out_line in _row(f"usage-out-{provider}-{model_name}-default")
        finally:
            chats.pop("u:c-live", None)


async def test_status_panel_total_only_without_per_model(fake_backend, make_app):
    """An event without per-model data leaves the group a plain static."""
    _assert_no_per_model_hydration(fake_backend)
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        chat = ensure_chat("u", "c-live2")
        try:
            assert apply_stream_event(chat, _usage_event()) == "usage"
            assert "token_usage_by_model" not in chat

            await app.screen.refresh_status(chat)
            await pilot.pause()

            # The total-only fallback is a static, not a collapsible group.
            widget = app.screen.query_one("#status-usage", SelectableStatic)
            text = str(widget.render())
            assert format_token_usage_compact(chat["token_usage"]) in text
            assert not list(widget.query("Collapsible"))
        finally:
            chats.pop("u:c-live2", None)


async def test_status_refresh_transition_to_effort_variant_keeps_ids_unique(
    fake_backend, make_app
):
    """A base->``#effort`` model transition refreshes without duplicate ids.

    The per-model usage ledger keeps one row per model string, so switching the
    chat's model to the same model with a reasoning-effort variant leaves both
    ``openai:gpt-5.6-sol`` and ``openai:gpt-5.6-sol#high`` in the ledger.  The
    status panel rebuilds its usage group from that ledger; the two rows used
    to derive the same widget id (the variant was dropped from the short model
    name), so the refresh raised a duplicate-id ``MountError``.  This drives the
    transition directly and asserts the rebuild completes with unique ids.
    """
    _assert_no_per_model_hydration(fake_backend)
    base = "openai:gpt-5.6-sol"
    variant = "openai:gpt-5.6-sol#high"
    app = make_app()
    async with app.run_test(size=(100, 30)) as pilot:
        await pilot.pause()
        chat = ensure_chat("u", "c-effort")
        try:
            chat["token_usage"] = dict(_TOTALS)
            chat["token_usage_by_model"] = {base: dict(_TOTALS)}
            chat["model_info"] = {
                "chat": {
                    "model": base,
                    "provider": "openai",
                    "modifiable": True,
                    "credential": {"provider": "openai", "requires_key": True},
                }
            }
            await app.screen.refresh_status(chat)
            await pilot.pause()

            # Transition: the same model now carries the reasoning-effort
            # variant.  The ledger keeps the earlier base-model row, so the
            # usage group must render both without colliding ids.
            chat["token_usage_by_model"] = {
                base: dict(_TOTALS),
                variant: dict(_TOTALS),
            }
            chat["model_info"]["chat"]["model"] = variant
            await app.screen.refresh_status(chat)
            await pilot.pause()
            # A second refresh exercises the rebuild again: the model-change
            # refresh can follow a streamed usage refresh.
            await app.screen.refresh_status(chat)
            await pilot.pause()

            usage = app.screen.query_one("#status-usage", Collapsible)
            usage.collapsed = False
            await pilot.pause()

            ids = [widget.id for widget in usage.query(SelectableStatic) if widget.id]
            assert ids, "the usage group rendered no rows"
            assert len(ids) == len(set(ids)), f"duplicate usage widget ids: {ids}"
            rendered = [
                str(widget.render()) for widget in usage.query(SelectableStatic)
            ]
            assert any("gpt-5.6-sol" in text for text in rendered)
            # The selected model and its ledger row keep the effort variant.
            assert chat["model_info"]["chat"]["model"] == variant
            assert variant in chat["token_usage_by_model"]
        finally:
            chats.pop("u:c-effort", None)
