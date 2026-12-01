# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Apply a run's model selection to the backend (ADR-0057).

Isolates the one piece of mutable backend state a run changes, the model
selection, so applying and resetting it happen in one place instead of being
scattered through the pipeline.


The run manager never touches the network, so the model overrides a run asks
for are applied here, before its first turn executes.  The helper drives the
same routes the dashboard uses (ADR-0042):

- ``GET /chat/{user_id}/{chat_id}/models/active`` reads the resolved model
  map per role;
- ``PUT /credentials/{user_id}`` stores one provider credential per distinct
  provider that the requested models need a key for; a credential write is
  additive only, because the backend exposes no route that removes a stored
  key;
- ``POST /chat/{user_id}/{chat_id}/models/overrides/{role}`` promotes one
  model into the chat's override for a role;
- a second ``GET`` of the active map verifies that every requested role now
  resolves with a credential, so a run never starts on a role that would fail
  on its first turn for want of a key.

Setup is all-or-nothing wherever the backend allows it.  The first active map
is read as a snapshot and both mutations are pre-validated against it before
the first write: an unknown role, or a role whose snapshot ``credential``
already requires a key that neither the environment nor a stored credential
supplies, is rejected up front.  Nothing is retried here (the run manager owns
retries).  The credentials are pushed before the overrides and are never rolled
back, since no inverse route exists.  A failed override or a failed final
verification restores every already overridden role to the model its snapshot
recorded, in reverse order, before the original error is re-raised unchanged.  A
role whose snapshot recorded no model is rejected up front, because it could not
be restored at all.  A role that a failed run could not restore even after its
retries is recorded in ``pending-overrides.jsonl`` under the workspace root and
retried before the next run of the same chat applies its own overrides, so a
failed run never leaves a permanent pin behind.

API keys are read from the environment only, through the SDK-convention
helper of :mod:`klea_utils.llm`, and are pushed once per provider.  The secret
is never logged, never stored in a record and never echoed in an error
message: only provider names, env-var names and credential sources appear in
the logs.

The module imports ``httpx`` and ``klea_utils`` lazily, so importing it stays
cheap and the rest of the package keeps working without the SDK installed.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

logger = logging.getLogger(__name__)

__all__ = ["ModelOverrideError", "apply_run_models", "check_override_roles"]

#: Largest slice of a backend error detail echoed in an exception message.
_DETAIL_LIMIT = 500

#: Number of attempts one overridden role gets to be restored to its snapshot
#: model before the pin is reported as stale.
_RESTORE_ATTEMPTS = 2

#: File, below the workspace root, that records the override restores a failed
#: run could not apply, so the next run of the same chat retries them instead of
#: leaving a permanent pin behind.
_PENDING_RESTORES_FILE_NAME = "pending-overrides.jsonl"


class ModelOverrideError(Exception):
    """A run's model override could not be applied.

    Carries the role the failure belongs to (when known), the HTTP status the
    backend answered with (when a request was made) and the backend ``detail``
    verbatim, so a caller can render a precise message without re-parsing the
    response.
    """

    def __init__(
        self,
        message: str,
        *,
        role: str | None = None,
        status: int | None = None,
        detail: str | None = None,
    ) -> None:
        """Record the failure message and, when known, where it happened."""
        super().__init__(message)
        self.message = message
        self.role = role
        self.status = status
        self.detail = detail
        logger.debug(
            "run_config: model override failed (role=%s, status=%s): %s",
            role,
            status,
            message,
        )


def apply_run_models(
    client: Any,
    base_url: str,
    user_id: str,
    chat_id: str,
    models: Mapping[str, str],
    *,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Apply ``models`` (role to model) to the chat and return the resolution.

    ``client`` is an injected HTTP client that belongs to its caller and is
    left open; pass ``None`` to have one created (and closed) here.  ``timeout``
    defaults to :data:`klea_eval.runners.http.DEFAULT_TIMEOUT_SECONDS`, the same
    value the HTTP runner uses.  ``env`` defaults to :data:`os.environ`.

    The returned mapping is the full active model map of the chat, as
    ``{role: model}``.  An empty ``models`` mapping makes no request at all.
    """
    requested = _normalise_models(models)
    if not requested:
        logger.debug("run_config: no model overrides requested")
        return {}

    base = _checked_base_url(base_url)
    user = _checked_identifier(user_id, "user_id")
    chat = _checked_identifier(chat_id, "chat_id")
    limit = _checked_timeout(timeout)
    environment = os.environ if env is None else env

    owns_client = client is None
    session = client
    if session is None:
        import httpx

        session = httpx.Client(timeout=limit)

    try:
        # A pin left by an earlier failed run of this chat is undone first, so
        # this run starts from the configuration its own snapshot records rather
        # than from the model a previous run could not restore.
        _retry_pending_restores(session, base, user, chat, limit, owns_client)
        before = _read_active_models(session, base, user, chat, limit, owns_client)
        _require_roles(requested, before)
        # Every override is rolled back to the model its snapshot recorded, so a
        # role whose snapshot names no model cannot be restored: pinning it would
        # leave the chat on this run's model for every later run.  Such a role is
        # rejected here, while nothing has been written yet.
        _require_snapshot_models(requested, before)

        secrets = _provider_secrets(requested, environment)
        _require_secrets(requested, before, secrets)

        for provider, secret in secrets.items():
            _push_credential(session, base, user, provider, secret, limit, owns_client)

        overridden: list[tuple[str, str]] = []
        try:
            for role, model in requested.items():
                _set_override(
                    session, base, user, chat, role, model, limit, owns_client
                )
                overridden.append((role, _snapshot_model(before, role)))

            resolved = _read_active_models(
                session, base, user, chat, limit, owns_client
            )
            _require_credentials(resolved, requested)
        except Exception:
            stale = _restore_overrides(
                session, base, user, chat, overridden, limit, owns_client
            )
            if stale:
                _record_pending_restores(base, user, chat, stale)
                logger.error(
                    "run_config: the run failed and role(s) %s could not be "
                    "restored; they are recorded as pending restores and retried "
                    "before the next run of this chat",
                    ", ".join(sorted(role for role, _model in stale)),
                )
            raise
    finally:
        if owns_client and session is not None:
            session.close()

    mapping = _role_models(resolved)
    logger.debug(
        "run_config: resolved %d role(s): %s", len(mapping), ", ".join(sorted(mapping))
    )
    return mapping


def check_override_roles(
    base_url: str,
    user_id: str,
    chat_id: str,
    roles: Mapping[str, str] | Iterable[str],
    *,
    timeout: float | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """Confirm every role of an override is exposed, without pushing anything.

    Read-only: the chat's active model map is read and a role the backend does
    not expose is rejected with the same :class:`ModelOverrideError` the apply
    path raises, but no credential is stored and no override is promoted.  A
    suite can therefore run this once before its first case starts, because the
    exposed role set is app-wide rather than per case.  ``roles`` is either the
    role-to-model mapping an override would use or a plain collection of role
    names.

    ``client`` belongs to its caller and is left open; pass ``None`` to have one
    created (and closed) here.  ``timeout`` defaults to
    :data:`klea_eval.runners.http.DEFAULT_TIMEOUT_SECONDS`, the same value
    :func:`apply_run_models` uses.

    The returned mapping is the chat's full active model map, as
    ``{role: config}``.  An empty ``roles`` selection makes no request at all
    and returns ``{}``.
    """
    if isinstance(roles, Mapping):
        raw_roles: Iterable[Any] = list(roles)
    elif isinstance(roles, str):
        raw_roles = [roles]
    else:
        raw_roles = list(roles)

    requested: dict[str, str] = {}
    for role in raw_roles:
        name = str(role).strip()
        if name:
            requested[name] = name

    if not requested:
        logger.debug("run_config: no override roles to check")
        return {}

    base = _checked_base_url(base_url)
    user = _checked_identifier(user_id, "user_id")
    chat = _checked_identifier(chat_id, "chat_id")
    limit = _checked_timeout(timeout)

    owns_client = client is None
    session = client
    if session is None:
        import httpx

        session = httpx.Client(timeout=limit)

    try:
        active = _read_active_models(session, base, user, chat, limit, owns_client)
        _require_roles(requested, active)
    finally:
        if owns_client and session is not None:
            session.close()

    logger.debug("run_config: checked %d override role(s)", len(requested))
    return active


def _normalise_models(models: Any) -> dict[str, str]:
    """Validate the requested mapping into ``{role: model}``, stripped."""
    if models is None:
        return {}
    if not isinstance(models, Mapping):
        raise ModelOverrideError(
            f"model overrides must be a mapping, got {type(models).__name__}"
        )

    requested: dict[str, str] = {}
    for role, model in models.items():
        role_text = str(role).strip()
        if not role_text:
            raise ModelOverrideError("a model override declares an empty role")
        if not isinstance(model, str) or not model.strip():
            raise ModelOverrideError(
                f"model for role '{role_text}' must be a non-empty string",
                role=role_text,
            )
        requested[role_text] = model.strip()

    logger.debug("run_config: %d role(s) requested", len(requested))
    return requested


def _checked_base_url(base_url: Any) -> str:
    """Return the base URL with its trailing slashes removed."""
    text = str(base_url or "").strip().rstrip("/")
    if not text:
        raise ModelOverrideError("no base URL to apply the model overrides to")
    return text


def _checked_identifier(value: Any, label: str) -> str:
    """Return a mandatory, non-empty identifier."""
    text = str(value or "").strip()
    if not text:
        raise ModelOverrideError(f"{label} must be a non-empty string")
    return text


def _checked_timeout(timeout: Any) -> float:
    """Return the request timeout, defaulting to the runner's own value."""
    if timeout is None:
        from klea_eval.runners.http import DEFAULT_TIMEOUT_SECONDS

        return float(DEFAULT_TIMEOUT_SECONDS)

    invalid = (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or timeout <= 0
    )
    if invalid:
        raise ModelOverrideError(f"timeout must be a positive number, got {timeout!r}")
    return float(timeout)


def _send(
    request: Any,
    url: str,
    *,
    timeout: float,
    owner: bool,
    body: Mapping[str, Any] | None = None,
) -> Any:
    """Perform one request, mapping transport failures to a local error.

    A client created here receives the per-request timeout; an injected client
    is configured by its owner and is called without one.  The request body is
    never echoed in the error, so a pushed secret cannot leak through it.
    """
    kwargs: dict[str, Any] = {}
    if owner:
        kwargs["timeout"] = timeout
    if body is not None:
        kwargs["json"] = dict(body)

    try:
        return request(url, **kwargs)
    except Exception as exc:
        raise ModelOverrideError(
            f"request to {url} failed: {type(exc).__name__}: {exc}"
        ) from exc


def _read_active_models(
    client: Any,
    base: str,
    user: str,
    chat: str,
    timeout: float,
    owner: bool,
) -> dict[str, Any]:
    """Read the chat's resolved model map from the backend."""
    url = f"{base}/chat/{quote(user, safe='')}/{quote(chat, safe='')}/models/active"
    response = _send(client.get, url, timeout=timeout, owner=owner)
    _ensure_success(response, "GET", url)

    payload = _response_payload(response, "GET", url)
    if not isinstance(payload, Mapping):
        raise ModelOverrideError(f"GET {url} returned a non-object model map")

    logger.debug("run_config: read %d active role(s)", len(payload))
    return dict(payload)


def _require_roles(requested: Mapping[str, str], active: Mapping[str, Any]) -> None:
    """Reject a role the backend does not expose before anything is pushed."""
    unknown = [role for role in requested if role not in active]
    if not unknown:
        return

    exposed = sorted(str(role) for role in active)
    exposed_text = ", ".join(exposed) if exposed else "none"
    raise ModelOverrideError(
        f"unknown role '{unknown[0]}' (the backend exposes: {exposed_text})",
        role=unknown[0],
    )


def _require_snapshot_models(
    requested: Mapping[str, str], active: Mapping[str, Any]
) -> None:
    """Reject a role whose snapshot names no model, before anything is pushed.

    Every override is rolled back to the model the snapshot recorded, so a role
    whose snapshot names no model has no previous value to restore: pinning it
    would leave the chat on the run's model for every later run.  Such a role is
    rejected here, while nothing has been written yet, so the failed run leaves
    no permanent pin behind.
    """
    unknown = [role for role in requested if not _snapshot_model(active, role)]
    if not unknown:
        return

    raise ModelOverrideError(
        f"role '{unknown[0]}' has no resolved model in the active map, so its "
        "override could not be rolled back",
        role=unknown[0],
    )


def _provider_secrets(
    requested: Mapping[str, str], environment: Mapping[str, str]
) -> dict[str, str]:
    """Collect one secret per provider that needs one, from the environment."""
    secrets: dict[str, str] = {}
    skipped: set[str] = set()

    for model in requested.values():
        provider = _provider_of(model)
        if provider is None or provider in secrets or provider in skipped:
            continue

        env_var = _env_var_for(provider)
        if env_var is None:
            skipped.add(provider)
            logger.debug("run_config: provider '%s' needs no API key", provider)
            continue

        secret = environment.get(env_var)
        if not isinstance(secret, str) or not secret.strip():
            skipped.add(provider)
            logger.debug("run_config: %s is unset for provider '%s'", env_var, provider)
            continue

        secrets[provider] = secret
        logger.debug("run_config: found a credential for provider '%s'", provider)

    return secrets


def _provider_of(model: str) -> str | None:
    """Return the ``<provider>`` half of a ``<provider>:<name>`` model string."""
    head, separator, _ = model.partition(":")
    if not separator:
        return None

    provider = head.strip()
    return provider or None


def _env_var_for(provider: str) -> str | None:
    """Return the SDK-convention env var of ``provider``, or ``None``.

    The naming rule belongs to :func:`klea_utils.llm.provider_api_key_env`; it is
    imported here rather than re-derived, so a provider that needs no key (a
    local runtime, for example) keeps returning ``None``.
    """
    try:
        from klea_utils.llm import provider_api_key_env
    except ImportError as exc:
        raise ModelOverrideError(
            f"could not import the provider key helper: {exc}"
        ) from exc

    name = provider_api_key_env(provider)
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _push_credential(
    client: Any,
    base: str,
    user: str,
    provider: str,
    secret: str,
    timeout: float,
    owner: bool,
) -> None:
    """Store one provider credential for the run's user."""
    url = f"{base}/credentials/{quote(user, safe='')}"
    body = {"provider": provider, "endpoint": "", "secret": secret}

    response = _send(client.put, url, timeout=timeout, owner=owner, body=body)
    _ensure_success(response, "PUT", url)

    logger.debug("run_config: stored a credential for provider '%s'", provider)


def _set_override(
    client: Any,
    base: str,
    user: str,
    chat: str,
    role: str,
    model: str,
    timeout: float,
    owner: bool,
) -> None:
    """Promote ``model`` into the chat's override of ``role``."""
    url = (
        f"{base}/chat/{quote(user, safe='')}/{quote(chat, safe='')}"
        f"/models/overrides/{quote(role, safe='')}"
    )
    body = {"model": model, "promote_default": False}

    response = _send(client.post, url, timeout=timeout, owner=owner, body=body)
    _ensure_success(response, "POST", url, role=role)

    logger.debug("run_config: set the override of role '%s'", role)


def _require_credentials(
    active: Mapping[str, Any], requested: Mapping[str, str]
) -> None:
    """Reject a requested role the backend still reports as keyless-credential."""
    for role in requested:
        config = active.get(role)
        if not isinstance(config, Mapping):
            raise ModelOverrideError(
                f"role '{role}' is missing from the active model map", role=role
            )

        credential = config.get("credential")
        if not isinstance(credential, Mapping):
            continue

        requires = bool(credential.get("requires_key"))
        source = credential.get("source")
        source_text = source.strip().lower() if isinstance(source, str) else ""
        if requires and source_text == "none":
            raise ModelOverrideError(
                f"role '{role}' still requires an API key after the override; "
                "no stored or environment credential was accepted",
                role=role,
            )


def _require_secrets(
    requested: Mapping[str, str],
    active: Mapping[str, Any],
    secrets: Mapping[str, str],
) -> None:
    """Reject a requested role that would run without a credential, up front.

    The predicate matches :func:`_require_credentials`: a snapshot role whose
    ``credential`` reports ``requires_key`` with ``source == "none"`` can only
    be satisfied by a credential pushed in this pass, so no override is attempted
    when neither a stored credential nor the environment supplies one.
    """
    for role, model in requested.items():
        config = active.get(role)
        credential = config.get("credential") if isinstance(config, Mapping) else None
        if not isinstance(credential, Mapping):
            continue

        requires = bool(credential.get("requires_key"))
        source = credential.get("source")
        source_text = source.strip().lower() if isinstance(source, str) else ""
        if not (requires and source_text == "none"):
            continue

        provider = _provider_of(model)
        if provider is not None and provider in secrets:
            continue

        raise ModelOverrideError(
            f"role '{role}' requires an API key that no environment credential "
            "provides; the override was not attempted",
            role=role,
        )


def _snapshot_model(active: Mapping[str, Any], role: str) -> str:
    """Return the model ``role`` resolved to in the ``before`` snapshot, or ``""``."""
    config = active.get(role)
    model = config.get("model") if isinstance(config, Mapping) else None
    return model if isinstance(model, str) else ""


def _restore_overrides(
    client: Any,
    base: str,
    user: str,
    chat: str,
    overridden: list[tuple[str, str]],
    timeout: float,
    owner: bool,
) -> list[tuple[str, str]]:
    """Restore every overridden role to its snapshot model, in reverse order.

    Best effort, but never silent: a restore is retried up to
    :data:`_RESTORE_ATTEMPTS` times, because a pin that outlives the run changes
    the model of every later run of the same chat.  A role the injected client
    still cannot restore gets one final, forced restore through a client created
    here and confirmed against a fresh read of the active map, so a caller-owned
    session that has been closed or misconfigured cannot keep the pin alive.
    The roles that remain pinned are returned together with the model they must
    be restored to, so the caller can record them for a later run instead of
    leaving the pin in place.  The original failure is never replaced: this
    helper returns, it does not raise.
    """
    stale: list[tuple[str, str]] = []
    for role, model in reversed(overridden):
        if not model:
            logger.warning(
                "run_config: cannot restore role '%s'; the snapshot recorded no model",
                role,
            )
            stale.append((role, model))
            continue

        last_error: ModelOverrideError | None = None
        for _ in range(_RESTORE_ATTEMPTS):
            try:
                _set_override(client, base, user, chat, role, model, timeout, owner)
            except ModelOverrideError as exc:
                last_error = exc
                logger.warning(
                    "run_config: could not restore role '%s' to %s (%s)",
                    role,
                    model,
                    exc,
                )
                continue
            logger.debug("run_config: restored role '%s' to %s", role, model)
            break
        else:
            if _force_restore(base, user, chat, role, model, timeout):
                logger.info(
                    "run_config: restored role '%s' to %s with a forced restore",
                    role,
                    model,
                )
                continue
            logger.error(
                "run_config: role '%s' is still pinned to its override after %d "
                "restore attempts and a forced restore; its previous model was %s (%s)",
                role,
                _RESTORE_ATTEMPTS,
                model,
                last_error,
            )
            stale.append((role, model))

    return stale


def _force_restore(
    base: str, user: str, chat: str, role: str, model: str, timeout: float
) -> bool:
    """Restore ``role`` through a fresh client and confirm it took effect.

    The injected client has already failed, so this final attempt uses a client
    created (and closed) here: a session its owner closed or misconfigured must
    not be able to keep the pin alive.  The active map is re-read afterwards, so
    the restore is only reported as successful once ``role`` resolves to
    ``model`` again.
    """
    try:
        import httpx
    except ImportError as exc:
        logger.warning("run_config: cannot force a restore without httpx (%s)", exc)
        return False

    try:
        with httpx.Client(timeout=timeout) as session:
            _set_override(session, base, user, chat, role, model, timeout, True)
            active = _read_active_models(session, base, user, chat, timeout, True)
    except (ModelOverrideError, OSError) as exc:
        logger.warning(
            "run_config: the forced restore of role '%s' failed (%s)", role, exc
        )
        return False

    current = _snapshot_model(active, role)
    if current != model:
        logger.warning(
            "run_config: role '%s' resolves to %s after a forced restore, not to %s",
            role,
            current or "no model",
            model,
        )
        return False

    logger.debug(
        "run_config: the forced restore of role '%s' to %s took effect", role, model
    )
    return True


def _pending_restores_path() -> Path:
    """Return the file that records the restores a failed run could not apply.

    It sits at the workspace root rather than inside a run, because the pin
    belongs to the chat and outlives the run that failed to undo it.
    """
    from klea_eval import workspace

    path = workspace.workspace_root() / _PENDING_RESTORES_FILE_NAME
    logger.debug(f"{path = }")
    return path


def _record_pending_restores(
    base: str, user: str, chat: str, restores: Sequence[tuple[str, str]]
) -> None:
    """Append ``restores`` to the pending-restore file, one JSON line each.

    Best effort: a ledger that cannot be written is logged and never replaces the
    original failure, which the caller re-raises unchanged.  A role whose
    previous model is unknown has nothing to restore, so it is not recorded.
    """
    lines = [
        json.dumps(
            {
                "base_url": base,
                "user_id": user,
                "chat_id": chat,
                "role": role,
                "model": model,
            },
            sort_keys=True,
            ensure_ascii=True,
        )
        for role, model in restores
        if model
    ]
    if not lines:
        return

    target = _pending_restores_path()
    payload = "".join(f"{line}\n" for line in lines).encode()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except OSError as exc:
        logger.warning("run_config: could not record the pending restores (%s)", exc)
        return

    logger.debug("run_config: recorded %d pending restore(s)", len(lines))


def _read_pending_restores() -> list[dict[str, str]]:
    """Return the recorded pending restores, skipping any damaged line.

    A missing ledger is normal and yields an empty list; an unreadable one is
    logged, because a lost restore can only be retried while it is recorded.
    """
    target = _pending_restores_path()
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as exc:
        logger.warning("run_config: could not read the pending restores (%s)", exc)
        return []

    required = {"base_url", "user_id", "chat_id", "role", "model"}
    entries: list[dict[str, str]] = []
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except ValueError:
            logger.warning(
                "run_config: skipping unparsable pending restore line %d", number
            )
            continue
        if not isinstance(data, Mapping):
            logger.warning(
                "run_config: skipping non-object pending restore line %d", number
            )
            continue
        entry = {
            str(key): value for key, value in data.items() if isinstance(value, str)
        }
        if not required <= set(entry):
            logger.warning(
                "run_config: skipping incomplete pending restore line %d", number
            )
            continue
        entries.append(entry)

    logger.debug("run_config: read %d pending restore(s)", len(entries))
    return entries


def _write_pending_restores(entries: Sequence[Mapping[str, str]]) -> None:
    """Rewrite the pending-restore file from ``entries``, or remove it if empty.

    The survivors are written to a fsynced sibling that is moved into place, so
    a crash never leaves a half-written ledger that a later run would misread.
    """
    target = _pending_restores_path()
    try:
        if not entries:
            target.unlink(missing_ok=True)
            logger.debug("run_config: cleared the pending restores")
            return

        payload = "".join(
            f"{json.dumps(dict(entry), sort_keys=True, ensure_ascii=True)}\n"
            for entry in entries
        ).encode()
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f"{target.name}.tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, target)
    except OSError as exc:
        logger.warning("run_config: could not rewrite the pending restores (%s)", exc)
        return

    logger.debug("run_config: kept %d pending restore(s)", len(entries))


def _retry_pending_restores(
    client: Any, base: str, user: str, chat: str, timeout: float, owner: bool
) -> None:
    """Retry the restores a failed run recorded for ``chat``, then drop them.

    Called before a run applies its own overrides, so a pin left by an earlier
    failed run is undone first and the chat starts from the configuration its
    snapshot records.  Entries of another chat or another backend are left alone,
    and an entry that still cannot be restored stays recorded for the next run,
    so a pin is retried rather than made permanent.
    """
    entries = _read_pending_restores()
    if not entries:
        return

    remaining: list[dict[str, str]] = []
    restored = 0
    for entry in entries:
        if (
            entry["base_url"] != base
            or entry["user_id"] != user
            or entry["chat_id"] != chat
        ):
            remaining.append(entry)
            continue
        try:
            _set_override(
                client,
                base,
                user,
                chat,
                entry["role"],
                entry["model"],
                timeout,
                owner,
            )
        except ModelOverrideError as exc:
            logger.warning(
                "run_config: could not restore role '%s' to %s (%s)",
                entry["role"],
                entry["model"],
                exc,
            )
            remaining.append(entry)
            continue
        restored += 1
        logger.debug(
            "run_config: retried the restore of role '%s' to %s",
            entry["role"],
            entry["model"],
        )

    if restored:
        _write_pending_restores(remaining)
    logger.debug(
        "run_config: retried %d pending restore(s), %d left", restored, len(remaining)
    )


def _role_models(active: Mapping[str, Any]) -> dict[str, str]:
    """Flatten the active model map into ``{role: model}``."""
    mapping: dict[str, str] = {}
    for role, config in active.items():
        model = config.get("model") if isinstance(config, Mapping) else None
        mapping[str(role)] = model if isinstance(model, str) else ""
    return mapping


def _ensure_success(
    response: Any, method: str, url: str, *, role: str | None = None
) -> None:
    """Raise a :class:`ModelOverrideError` for a 4xx or 5xx answer."""
    status = getattr(response, "status_code", None)
    if isinstance(status, bool) or not isinstance(status, int) or status < 400:
        return

    detail = _response_detail(response)
    message = f"{method} {url} answered {status}"
    if detail:
        message = f"{message}: {detail}"
    raise ModelOverrideError(message, role=role, status=status, detail=detail or None)


def _response_detail(response: Any) -> str:
    """Return the backend ``detail`` of a failed response, verbatim."""
    payload: Any = None
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001
        payload = None

    detail = payload.get("detail") if isinstance(payload, Mapping) else None
    if detail is not None:
        text = _as_text(detail)
        if text:
            return text

    return _body_text(response)


def _as_text(value: Any) -> str:
    """Render an error detail as one bounded ASCII string."""
    if isinstance(value, str):
        return value.strip()[:_DETAIL_LIMIT]
    try:
        rendered = json.dumps(value, sort_keys=True, ensure_ascii=True, default=str)
    except (TypeError, ValueError):
        return str(value)[:_DETAIL_LIMIT]
    return rendered[:_DETAIL_LIMIT]


def _body_text(response: Any) -> str:
    """Return the bounded body of a failed response, or an empty string."""
    try:
        text = response.text
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(text, str):
        return ""
    return text.strip()[:_DETAIL_LIMIT]


def _response_payload(response: Any, method: str, url: str) -> Any:
    """Return the parsed body of a successful response."""
    try:
        return response.json()
    except Exception as exc:
        raise ModelOverrideError(
            f"{method} {url} did not return JSON: {type(exc).__name__}: {exc}"
        ) from exc
