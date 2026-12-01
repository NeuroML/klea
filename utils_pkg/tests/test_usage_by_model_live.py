#!/usr/bin/env python3
"""Tests for the live per-model token usage carried by ``usage`` events.

A node emits this invocation's per-model delta in
``data["details"]["by_model"]``, keyed by the ledger's effective model name
(the same key the hydration endpoint projects as ``usage_by_model``), so the
frontends accumulate ``token_usage_by_model`` live instead of only on a
reload.  These tests pin that contract:

* the emitted payload carries the per-model delta keyed by model name;
* the shared reducer merges it, and formatting yields per-model rows;
* an absent (or empty) field keeps the total-only fallback.

File: tests/test_usage_by_model_live.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from types import SimpleNamespace
from typing import cast

from klea_utils.graph.schemas import TokenUsage
from klea_utils.nodes.abstract import AbstractLLMNode
from klea_utils.ui.state import (
    ChatData,
    format_token_usage,
    format_token_usage_by_model,
    format_token_usage_compact,
)
from klea_utils.ui.stream_events import apply_stream_event

#: The four counters a usage event (and its per-model delta) carries.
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


def _method(cls, name):
    """Return *name* from *cls*'s MRO, wherever it is defined."""
    for klass in cls.__mro__:
        if name in klass.__dict__:
            return klass.__dict__[name]
    raise AttributeError(name)


def _get_usage_for(model):
    """Call the node's ``_get_usage`` hook with a stub ``self``.

    The hook is read straight from the class and driven with a minimal
    ``self`` so the test needs neither graph wiring nor a full node instance.
    """
    get_usage = _method(AbstractLLMNode, "_get_usage")
    stub_self = SimpleNamespace(
        logger=logging.getLogger(__name__),
        _effective_model_name=lambda: model,
    )
    usage = TokenUsage.model_validate(_TOTALS)
    ctx = SimpleNamespace(
        token_usage=usage,
        llm_calls=1,
        usage_attempts=[usage],
    )
    return get_usage(stub_self, ctx)


def test_usage_event_payload_carries_per_model_delta():
    """The emitted usage payload keys this node's delta by model name."""
    data = _get_usage_for("openai:gpt-4o")

    assert data is not None
    assert data.details["by_model"] == {
        "openai:gpt-4o": TokenUsage.model_validate(_TOTALS).model_dump()
    }
    # The flat totals stay untouched next to the new field.
    assert data.details["input_tokens"] == 10
    assert data.details["llm_calls"] == 1


def test_usage_event_payload_falls_back_to_unknown_model():
    """An unnamed model keys the delta as ``unknown``, as the ledger does."""
    data = _get_usage_for("   ")

    assert data is not None
    assert list(data.details["by_model"]) == ["unknown"]


def test_usage_event_accumulates_per_model_rows():
    """Reducing the live event yields per-model rows, not just a total."""
    chat = cast(ChatData, {})
    event = _usage_event(by_model={"openai:gpt-4o": dict(_TOTALS)})

    assert apply_stream_event(chat, event) == "usage"
    assert chat["token_usage"] == _TOTALS
    assert chat["token_usage_by_model"] == {"openai:gpt-4o": _TOTALS}

    rows = format_token_usage_by_model(chat["token_usage_by_model"])
    assert rows == [
        (
            "openai:gpt-4o",
            format_token_usage(chat["token_usage_by_model"]["openai:gpt-4o"]),
        )
    ]
    assert rows[0][1] == "10 in (2 cached) / 5 out"


def test_usage_events_accumulate_per_model_across_nodes():
    """Successive events sum per model and keep the models separate."""
    chat = cast(ChatData, {})
    apply_stream_event(
        chat,
        _usage_event(by_model={"openai:gpt-4o": dict(_TOTALS)}, node="Planner"),
    )
    apply_stream_event(
        chat,
        _usage_event(
            by_model={"openai:gpt-4o": {"input_tokens": 1, "output_tokens": 2}},
            node="Answer",
            input_tokens=1,
            output_tokens=2,
            total_tokens=3,
            cached_tokens=0,
        ),
    )
    apply_stream_event(
        chat,
        _usage_event(
            by_model={"anthropic:claude": {"input_tokens": 7, "output_tokens": 3}},
            node="Answer",
            input_tokens=7,
            output_tokens=3,
            total_tokens=10,
            cached_tokens=0,
        ),
    )

    by_model = chat["token_usage_by_model"]
    assert by_model["openai:gpt-4o"] == {
        "input_tokens": 11,
        "output_tokens": 7,
        "total_tokens": 15,
        "cached_tokens": 2,
    }
    assert by_model["anthropic:claude"] == {
        "input_tokens": 7,
        "output_tokens": 3,
        "total_tokens": 0,
        "cached_tokens": 0,
    }
    # Rows are sorted by model name for a deterministic pane ordering.
    assert [model for model, _ in format_token_usage_by_model(by_model)] == [
        "anthropic:claude",
        "openai:gpt-4o",
    ]


def test_per_model_delta_adds_to_hydrated_totals():
    """A live delta accumulates on top of the hydrated per-model totals."""
    chat = cast(
        ChatData,
        {
            "token_usage_by_model": {
                "openai:gpt-4o": {
                    "input_tokens": 100,
                    "output_tokens": 50,
                    "total_tokens": 150,
                    "cached_tokens": 0,
                }
            }
        },
    )

    apply_stream_event(chat, _usage_event(by_model={"openai:gpt-4o": dict(_TOTALS)}))

    assert chat["token_usage_by_model"]["openai:gpt-4o"] == {
        "input_tokens": 110,
        "output_tokens": 55,
        "total_tokens": 165,
        "cached_tokens": 2,
    }


def test_usage_event_without_per_model_stays_total_only():
    """An absent field keeps the total-only fallback and adds no rows."""
    chat = cast(ChatData, {})

    assert apply_stream_event(chat, _usage_event()) == "usage"
    assert chat["token_usage"] == _TOTALS
    assert "token_usage_by_model" not in chat
    assert format_token_usage_by_model(chat.get("token_usage_by_model")) == []
    # The pane still heads with the total line.
    assert format_token_usage_compact(chat["token_usage"]) == "10 in/5 out/2 cached"


def test_usage_event_with_empty_per_model_stays_total_only():
    """An empty mapping is treated exactly like an absent one."""
    chat = cast(ChatData, {})

    assert apply_stream_event(chat, _usage_event(by_model={})) == "usage"
    assert "token_usage_by_model" not in chat
    assert format_token_usage_by_model(chat.get("token_usage_by_model")) == []


def test_live_payload_renders_the_same_rows_as_hydration():
    """The emitted payload and the hydrated projection format identically."""
    data = _get_usage_for("openai:gpt-4o")
    chat = cast(ChatData, {})
    apply_stream_event(
        chat, {"type": "usage", "node": "Planner", "data": {"details": data.details}}
    )

    live_rows = format_token_usage_by_model(chat["token_usage_by_model"])
    hydrated_rows = format_token_usage_by_model(
        {"openai:gpt-4o": TokenUsage.model_validate(_TOTALS).model_dump()}
    )

    assert live_rows == hydrated_rows
    assert live_rows[0][0] == "openai:gpt-4o"
