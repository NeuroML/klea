#!/usr/bin/env python3
"""
Generic per-request entry-options validation engine.

Frontends may send a small, app-defined set of named ``options`` with a chat
request (the agent's ``mode`` or ``access_level``, for example).  An unknown
option or a bad value must be rejected instead of silently dropped, so each
app declares the options it accepts as an :class:`OptionSpec` table and runs
the incoming mapping through :func:`apply_options`.

The engine owns the validation rules only and knows nothing about any app:

- the input must be a mapping (``None`` and ``{}`` mean "no options");
- every key must be a string and must be declared in the table;
- every value is validated by its spec's ``parse`` callable and mapped to its
  extra-state fragment by ``to_extra_state``;
- every failure is a :class:`ValueError` whose message names the offending
  key, which is what a payload field validator needs for its 422 detail.

:func:`apply_options` returns the extras dict the caller hands to the shared
chat plumbing as ``extra_state`` (:func:`klea_utils.api.chat_core.run_query`,
:func:`klea_utils.api.chat_core.stream_response`), so the validated values
reach the graph's initial state while this shared module stays app-agnostic
(ADR-0031, ADR-0066).

File: klea_utils/api/options.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "OptionSpec",
    "OptionTable",
    "apply_options",
]


@dataclass(frozen=True, slots=True)
class OptionSpec:
    """How one named entry option is validated and mapped into extra state.

    :param parse: Validates the raw request value and returns the normalised
        value; raises ``ValueError`` for a value it rejects.
    :param to_extra_state: Maps the validated value onto the fragment of the
        graph's initial state the option contributes, e.g.
        ``{"mode": {"requested": "scientific"}}``.
    """

    parse: Callable[[Any], Any]
    to_extra_state: Callable[[Any], dict[str, Any]]


#: Table of the options one entry point accepts, keyed by option name.
OptionTable = Mapping[str, OptionSpec]


def _allowed_text(table: Mapping[str, OptionSpec]) -> str:
    """Render the table's sorted option names for an unknown-option message.

    :param table: The option table the request was validated against.
    :returns: A comma-separated list of the accepted names, or ``none`` when
        the table accepts no options at all.
    """
    names = sorted(str(name) for name in table)
    return ", ".join(names) if names else "none"


def _parse_value(key: str, spec: OptionSpec, raw: Any) -> Any:
    """Validate one raw option value through the spec's ``parse`` callable.

    :param key: The option name, used to name it in any error message.
    :param spec: The option's specification.
    :param raw: The raw value taken from the request mapping.
    :returns: The validated value returned by ``spec.parse``.
    :raises ValueError: When the value is rejected, naming the option.
    """
    try:
        return spec.parse(raw)
    except (ValueError, TypeError) as exc:
        logger.debug("options: rejecting option '%s': %s", key, exc)
        raise ValueError(f"invalid value for option '{key}': {exc}") from exc


def _extra_fragment(key: str, spec: OptionSpec, value: Any) -> dict[str, Any]:
    """Map one validated option value onto its extra-state fragment.

    :param key: The option name, used to name it in any error message.
    :param spec: The option's specification.
    :param value: The validated value produced by ``spec.parse``.
    :returns: A plain dict of the initial-state fields the option sets.
    :raises ValueError: When the spec yields something that is not a mapping.
    """
    fragment = spec.to_extra_state(value)
    if not isinstance(fragment, Mapping):
        raise ValueError(  # noqa: TRY004 - fail-closed ValueError contract
            f"option '{key}' produced a non-mapping extra state fragment: "
            f"{type(fragment).__name__}"
        )
    return dict(fragment)


def apply_options(
    options: Mapping[str, Any] | None,
    table: Mapping[str, OptionSpec],
) -> dict[str, Any]:
    """Validate ``options`` against ``table`` and return the extras dict.

    Each accepted option is validated by its spec and mapped to the fragment
    of the graph's initial state it contributes; the fragments are merged in
    request order with :meth:`dict.update`.  The returned dict is what a
    caller passes to the shared chat plumbing as ``extra_state``.

    ``None`` and an empty mapping both mean "no options" and return ``{}``, so
    a request that sends no options is never rejected.  Every failure is a
    :class:`ValueError` whose message names the offending key: a non-mapping
    input, a non-string key, an unknown key, or a value the spec rejects.

    :param options: The request's ``options`` mapping, or ``None``.
    :param table: The options the entry point accepts, keyed by option name.
    :returns: The merged extra-state dict (``{}`` when there are no options).
    :raises ValueError: On a non-mapping input, a non-string key, an unknown
        option, or a value the option's spec rejects.
    """
    if options is None:
        return {}
    if not isinstance(options, Mapping):
        raise ValueError(  # noqa: TRY004 - fail-closed ValueError contract
            f"options must be a mapping, got {type(options).__name__}"
        )
    if not options:
        return {}

    extras: dict[str, Any] = {}
    for key, raw in options.items():
        if not isinstance(key, str):
            raise ValueError(  # noqa: TRY004 - fail-closed ValueError contract
                f"option names must be strings, got {type(key).__name__}"
            )
        spec = table.get(key)
        if spec is None:
            raise ValueError(
                f"unknown option '{key}' (allowed: {_allowed_text(table)})"
            )
        parsed = _parse_value(key, spec, raw)
        extras.update(_extra_fragment(key, spec, parsed))

    logger.debug("options: validated %d option(s): %s", len(options), sorted(options))
    return extras
