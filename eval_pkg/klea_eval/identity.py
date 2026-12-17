# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Deterministic run identity derivation for the evaluation harness.

The run id is a pure function of the inputs that define a run (the case, the
suite, the model selection and the run configuration), so re-running the same
configuration yields the same id and an existing run is detected instead of
duplicated.


A run is identified by the triple ``(run_id, user_id, chat_id)`` (ADR-0057).
Every identifier is derived from the case inputs, never generated randomly, so
the same ``case_id`` and ``harness_seed`` always produce the same identifiers
and re-runs are comparable and resumable (decision D6, ADR-0057, ADR-0060).

Derivation rules:

- ``run_id`` is a UUID v5 over ``RUN_NAMESPACE`` and the length-prefixed
  name ``"<len(case_id)>:<case_id>:<len(seed)>:<seed>"``, suffixed with
  ``"|<config>"`` when a result-affecting configuration (model overrides,
  endpoint, base URL, entry options) is supplied, where ``<config>`` is its
  ``sort_keys`` JSON serialisation.  The length prefix makes the encoding
  unambiguous, so a ``:`` or ``|`` inside a case id or seed can no longer
  collide with another pair.
- ``user_id`` is a UUID v5 over ``USER_NAMESPACE`` and the same name, so it is
  deterministic in the same inputs while staying independent of ``run_id``.
- ``chat_id`` is a UUID v5 over ``CHAT_NAMESPACE`` and the name
  ``"<run_id>:<user_id>"``, suffixed with ``"|attempt=<n>"`` and/or
  ``"|revision=<n>"`` when a run is retried or overwritten, so every attempt
  starts a fresh backend chat history (ADR-0057, ADR-0060).

The resolved per-role model map is deliberately absent from the derivation: it
is only recorded in ``run.json`` and ``metrics.jsonl``, never in an identifier.

The namespace constants are fixed :class:`uuid.UUID` literals and must never
be changed: doing so would silently change every derived identifier. Nothing
here is random (``uuid4`` is never used) and only the standard library is
imported, so the module stays cheap to load.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "CHAT_NAMESPACE",
    "RUN_NAMESPACE",
    "USER_NAMESPACE",
    "Identity",
    "derive_chat_id",
    "derive_identity",
    "derive_run_id",
    "derive_user_id",
]

#: Namespace for UUID v5 ``run_id`` derivation (ADR-0057).
RUN_NAMESPACE = uuid.UUID("5d2b1c9e-6a41-4f6b-8a0d-2e7c9f1b3a51")

#: Namespace for UUID v5 ``user_id`` derivation.
USER_NAMESPACE = uuid.UUID("9c4e7a12-3b58-4d0f-9e61-7a2d5c8b4f63")

#: Namespace for UUID v5 ``chat_id`` derivation (ADR-0057, ADR-0060).
CHAT_NAMESPACE = uuid.UUID("c1a6f3d2-8e74-4b09-a5d3-1f6b2e9c7a84")


def _seed_text(harness_seed: str | int) -> str:
    """Normalise ``harness_seed`` to the text used in the UUID v5 name."""
    text = str(harness_seed).strip()
    if not text:
        raise ValueError("harness_seed must be a non-empty string or integer")
    logger.debug("identity: %s %s", f"{text = }", f"{harness_seed = }")
    return text


def _clean_mapping(value: Any) -> dict[str, str]:
    """Return ``value`` as a stripped ``str -> str`` mapping, dropping empties."""
    if not isinstance(value, Mapping):
        return {}
    cleaned: dict[str, str] = {}
    for key, item in value.items():
        key_text = str(key).strip()
        if not key_text or item is None:
            continue
        cleaned[key_text] = str(item).strip()
    return cleaned


def _config_text(
    model_overrides: Any = None,
    endpoint: str | None = None,
    base_url: str | None = None,
    options: Any = None,
) -> str:
    """Serialise the result-affecting configuration deterministically.

    The payload is dumped with ``sort_keys`` so the same configuration always
    yields the same text.  An empty configuration yields the empty string and
    leaves the plain length-prefixed
    ``"<len(case_id)>:<case_id>:<len(seed)>:<seed>"`` name unchanged.  The base
    URL is normalised like the runner and the model-override helper do (stripped,
    with its trailing slashes removed) and only enters the payload when one is
    supplied, so an id derived without a base URL stays byte-identical.  Entry
    options are normalised like the model overrides and enter the payload only
    when non-empty, so an options-free id also stays byte-identical while two
    different option sets derive distinct ids (ADR-0066).
    """
    payload: dict[str, Any] = {}
    overrides = _clean_mapping(model_overrides)
    if overrides:
        payload["model_overrides"] = overrides
    endpoint_text = str(endpoint).strip() if endpoint is not None else ""
    if endpoint_text:
        payload["endpoint"] = endpoint_text
    base_text = str(base_url).strip().rstrip("/") if base_url is not None else ""
    if base_text:
        payload["base_url"] = base_text
    options_map = _clean_mapping(options)
    if options_map:
        payload["options"] = options_map
    if not payload:
        return ""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _case_seed_name(
    case_id: str,
    harness_seed: str | int,
    config: str = "",
) -> str:
    """Build the length-prefixed UUID v5 name, plus ``config``.

    The name is ``"<len(case_id)>:<case_id>:<len(seed)>:<seed>"``; the length
    prefix makes the encoding unambiguous, so a ``:`` or ``|`` inside a case
    id or seed can no longer collide with another pair.
    """
    case = case_id.strip()
    if not case:
        raise ValueError("case_id must be a non-empty string")
    seed = _seed_text(harness_seed)
    name = f"{len(case)}:{case}:{len(seed)}:{seed}"
    if config:
        name = f"{name}|{config}"
    return name


def derive_run_id(
    case_id: str,
    harness_seed: str | int,
    *,
    model_overrides: Any = None,
    endpoint: str | None = None,
    base_url: str | None = None,
    options: Any = None,
) -> str:
    """Derive the deterministic ``run_id`` for ``case_id`` and ``harness_seed``.

    The result is a UUID v5 string: the same inputs and the same
    result-affecting configuration always give the same id.  Two different
    model sets, endpoints, base URLs or entry option sets for one case and seed
    therefore derive two distinct run ids.
    """
    config = _config_text(model_overrides, endpoint, base_url, options)
    name = _case_seed_name(case_id, harness_seed, config)
    identifier = uuid.uuid5(RUN_NAMESPACE, name)
    run_id = str(identifier)
    logger.debug(
        "identity: %s %s %s", f"{case_id = }", f"{harness_seed = }", f"{run_id = }"
    )
    return run_id


def derive_user_id(case_id: str, harness_seed: str | int) -> str:
    """Derive the deterministic ``user_id`` for ``case_id`` and ``harness_seed``."""
    name = _case_seed_name(case_id, harness_seed)
    identifier = uuid.uuid5(USER_NAMESPACE, name)
    user_id = str(identifier)
    logger.debug(
        "identity: %s %s %s", f"{case_id = }", f"{harness_seed = }", f"{user_id = }"
    )
    return user_id


def _checked_counter(value: Any, label: str) -> int:
    """Validate a non-negative ``attempt`` or ``revision`` counter."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{label} must be a non-negative integer")
    if value < 0:
        raise ValueError(f"{label} must be a non-negative integer")
    return value


def _chat_discriminator(attempt: int, revision: int, turn: int = 0) -> str:
    """Return the ``attempt``/``revision``/``turn`` suffix of the ``chat_id`` name.

    ``turn`` is appended last and only when it is non-zero, so an id derived
    without a turn stays byte-identical to the earlier ``attempt``/``revision``
    only encoding while a per-turn retry counter can no longer collide with the
    retry of another turn.
    """
    attempts = _checked_counter(attempt, "attempt")
    revisions = _checked_counter(revision, "revision")
    turns = _checked_counter(turn, "turn")
    parts: list[str] = []
    if attempts:
        parts.append(f"attempt={attempts}")
    if revisions:
        parts.append(f"revision={revisions}")
    if turns:
        parts.append(f"turn={turns}")
    return "|".join(parts)


def derive_chat_id(
    run_id: str,
    user_id: str,
    *,
    attempt: int = 0,
    revision: int = 0,
    turn: int = 0,
) -> str:
    """Derive the deterministic ``chat_id`` for a run and its user.

    The name is ``"<run_id>:<user_id>"`` over :data:`CHAT_NAMESPACE`
    (ADR-0057, ADR-0060).  A non-zero ``attempt``, ``revision`` or ``turn``
    appends a ``"|attempt=<n>"``, ``"|revision=<n>"`` and/or ``"|turn=<n>"``
    discriminator, so a retried turn, an overwritten run and the retry of
    another turn each start a fresh backend chat while the plain derivation
    stays pinned.  The per-turn attempt counter restarts on every turn, so the
    turn number is what keeps two ``(turn, attempt)`` pairs apart.
    """
    run_text = run_id.strip()
    user_text = user_id.strip()
    if not run_text or not user_text:
        raise ValueError("run_id and user_id must be non-empty strings")
    name = f"{run_text}:{user_text}"
    suffix = _chat_discriminator(attempt, revision, turn)
    if suffix:
        name = f"{name}|{suffix}"
    identifier = uuid.uuid5(CHAT_NAMESPACE, name)
    chat_id = str(identifier)
    logger.debug(
        "identity: %s %s %s %s %s %s",
        f"{run_id = }",
        f"{user_id = }",
        f"{chat_id = }",
        f"{attempt = }",
        f"{revision = }",
        f"{turn = }",
    )
    return chat_id


@dataclass(frozen=True, slots=True)
class Identity:
    """The deterministic identifier triple of one evaluation run (ADR-0057)."""

    case_id: str
    harness_seed: str
    run_id: str
    user_id: str
    chat_id: str
    attempt: int = 0
    revision: int = 0


def derive_identity(
    case_id: str,
    harness_seed: str | int,
    *,
    model_overrides: Any = None,
    endpoint: str | None = None,
    base_url: str | None = None,
    options: Any = None,
    attempt: int = 0,
    revision: int = 0,
) -> Identity:
    """Derive the full :class:`Identity` for ``case_id`` and ``harness_seed``.

    ``model_overrides``, ``endpoint``, ``base_url`` and ``options`` are the
    result-affecting configuration of the run: they enter the ``run_id`` name,
    so the same case and seed under two model sets, two backends or two entry
    option sets derive two distinct runs.  The resolved per-role model map is
    not part of the identity: it is only recorded in ``run.json`` and
    ``metrics.jsonl``.  ``attempt`` and ``revision`` only enter the ``chat_id``
    name: a retried or overwritten run keeps its ``run_id`` but starts a fresh
    backend chat.
    """
    run_id = derive_run_id(
        case_id,
        harness_seed,
        model_overrides=model_overrides,
        endpoint=endpoint,
        base_url=base_url,
        options=options,
    )
    user_id = derive_user_id(case_id, harness_seed)
    chat_id = derive_chat_id(run_id, user_id, attempt=attempt, revision=revision)
    identity = Identity(
        case_id=case_id,
        harness_seed=str(harness_seed),
        run_id=run_id,
        user_id=user_id,
        chat_id=chat_id,
        attempt=attempt,
        revision=revision,
    )
    logger.debug("identity: %s", f"{identity = }")
    return identity
