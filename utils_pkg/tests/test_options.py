#!/usr/bin/env python3
"""
Unit tests for the generic entry-options validation engine.

Covers :class:`klea_utils.api.options.OptionSpec` and
:func:`klea_utils.api.options.apply_options`: a valid mapping converted
through its mapper, empty/None options, unknown keys, rejected values,
non-mapping input and non-string keys.  No app code is imported: the engine
must stay app-agnostic (ADR-0031, ADR-0066).

File: tests/test_options.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from dataclasses import FrozenInstanceError
from typing import Any, cast

import pytest
from klea_utils.api.options import OptionSpec, apply_options


def _choice_spec() -> OptionSpec:
    """Return a spec accepting only ``"general"``/``"scientific"``."""

    def parse(raw: object) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"expected a string, got {type(raw).__name__}")  # noqa: TRY004 - fail-closed ValueError contract
        text = raw.strip()
        if text not in {"general", "scientific"}:
            raise ValueError(f"expected one of general, scientific; got {raw!r}")
        return text

    def to_extra_state(value: object) -> dict:
        return {"mode": {"requested": value}}

    return OptionSpec(parse=parse, to_extra_state=to_extra_state)


def _access_spec() -> OptionSpec:
    """Return a spec mapping the access-level value straight into state."""

    def parse(raw: object) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"expected a string, got {type(raw).__name__}")  # noqa: TRY004 - fail-closed ValueError contract
        text = raw.strip()
        if text not in {"read_only", "full"}:
            raise ValueError(f"expected read_only or full; got {raw!r}")
        return text

    def to_extra_state(value: object) -> dict:
        return {"access_level": value}

    return OptionSpec(parse=parse, to_extra_state=to_extra_state)


def _table() -> dict:
    """Return the two-option table the tests validate against."""
    return {"mode": _choice_spec(), "access_level": _access_spec()}


def test_valid_mapping_is_converted_through_its_mapper():
    """A declared option is parsed and mapped into its extra state."""
    extras = apply_options({"mode": "scientific"}, _table())
    assert extras == {"mode": {"requested": "scientific"}}


def test_multiple_options_are_merged():
    """Every declared option contributes its fragment to the result."""
    extras = apply_options({"mode": "general", "access_level": "read_only"}, _table())
    assert extras == {
        "mode": {"requested": "general"},
        "access_level": "read_only",
    }


def test_option_value_is_stripped_before_mapping():
    """The spec's parse callable receives the raw value and normalises it."""
    extras = apply_options({"mode": "  scientific  "}, _table())
    assert extras == {"mode": {"requested": "scientific"}}


@pytest.mark.parametrize("options", [None, {}])
def test_none_and_empty_options_yield_empty_dict(options):
    """No options (``None`` or ``{}``) is never an error and yields ``{}``."""
    assert apply_options(options, _table()) == {}


def test_empty_table_accepts_an_empty_mapping():
    """A table with no options accepts an empty request mapping."""
    assert apply_options({}, {}) == {}


def test_unknown_key_raises_and_names_the_key():
    """An undeclared option is rejected with a message naming it."""
    with pytest.raises(ValueError) as excinfo:
        apply_options({"temperature": 0.5}, _table())
    message = str(excinfo.value)
    assert "temperature" in message
    assert "unknown option" in message
    # The allowed list is rendered sorted for a stable message.
    assert "access_level, mode" in message


def test_unknown_key_reports_none_with_an_empty_table():
    """An empty table renders ``none`` as the allowed list."""
    with pytest.raises(ValueError) as excinfo:
        apply_options({"mode": "general"}, {})
    message = str(excinfo.value)
    assert "mode" in message
    assert "none" in message


def test_rejected_value_raises_and_names_the_key():
    """A value the spec rejects becomes a ValueError naming the option."""
    with pytest.raises(ValueError) as excinfo:
        apply_options({"mode": "verbose"}, _table())
    message = str(excinfo.value)
    assert "mode" in message
    assert "invalid value" in message
    assert "verbose" in message


def test_wrong_value_type_raises():
    """A value of the wrong type is rejected by the spec's parse callable."""
    with pytest.raises(ValueError) as excinfo:
        apply_options({"mode": 3}, _table())
    message = str(excinfo.value)
    assert "mode" in message
    assert "int" in message


def test_non_mapping_input_raises():
    """A non-mapping ``options`` value is rejected outright."""
    with pytest.raises(ValueError) as excinfo:
        apply_options(cast(Any, ["mode=general"]), _table())
    message = str(excinfo.value)
    assert "options must be a mapping" in message
    assert "list" in message


def test_string_input_is_not_a_mapping():
    """A bare string is a non-mapping input, not a mapping of characters."""
    with pytest.raises(ValueError) as excinfo:
        apply_options(cast(Any, "general"), _table())
    assert "options must be a mapping" in str(excinfo.value)


def test_non_string_key_raises():
    """A non-string option name is rejected before any lookup."""
    with pytest.raises(ValueError) as excinfo:
        apply_options(cast(Any, {1: "general"}), _table())
    message = str(excinfo.value)
    assert "option names must be strings" in message
    assert "int" in message


def test_non_mapping_fragment_raises():
    """A spec whose mapper returns a non-mapping is rejected, naming the key."""
    spec = OptionSpec(parse=lambda raw: raw, to_extra_state=lambda value: value)
    with pytest.raises(ValueError) as excinfo:
        apply_options({"custom": "x"}, {"custom": spec})
    message = str(excinfo.value)
    assert "custom" in message
    assert "non-mapping" in message


def test_option_spec_is_immutable():
    """An :class:`OptionSpec` is a frozen dataclass."""
    spec = _choice_spec()
    with pytest.raises(FrozenInstanceError):
        setattr(spec, "parse", lambda raw: raw)  # noqa: B010
