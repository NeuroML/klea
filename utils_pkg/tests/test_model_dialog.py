"""Tests for the model configuration dialog helpers.

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from klea_utils.ui.web.nicegui.components.model_dialog import _role_label


def test_role_label_formats_underscored_keys():
    """Underscored role keys render as readable tab labels."""
    assert _role_label("tool_picker") == "Tool picker"
    assert _role_label("chat") == "Chat"
    assert _role_label("embedding") == "Embedding"


from klea_utils.ui.model_config import (
    build_model_string,
    capability_note,
    parse_model_origin,
    reasoning_effort_options,
)


def test_capability_note_flags_unsupported_temperature():
    note = capability_note({"temperature": False})
    assert isinstance(note, str)
    assert note != ""
    assert capability_note({"temperature": True}) == ""
    assert capability_note({}) == ""
    assert capability_note(None) == ""


def test_reasoning_effort_options_reads_advertised_values():
    options = {
        "reasoning_options": [
            {"type": "toggle"},
            {"type": "effort", "values": ["low", "high"]},
        ]
    }
    assert reasoning_effort_options(options) == ["low", "high"]
    assert reasoning_effort_options({}) == []
    assert reasoning_effort_options(None) == []
    assert reasoning_effort_options({"reasoning_options": "toggle"}) == []
    assert reasoning_effort_options({"reasoning_options": [{"type": "effort"}]}) == []


def test_variant_round_trip_through_model_string():
    assert (
        build_model_string("openai", "gpt-4o", variant="high") == "openai:gpt-4o#high"
    )
    origin = parse_model_origin("openai:gpt-4o#high")
    assert origin.variant == "high"
    assert (
        build_model_string("openai", "gpt-4o", original=origin) == "openai:gpt-4o#high"
    )
