#!/usr/bin/env python3
"""
Model-configuration modal for the Klea TUI.

A per-role editor for the active chat's models, mirroring the web's model
dialog: each role (chat / plan / guard / ...) gets provider, model, a
HuggingFace backend + inference provider, and an optional custom URL; the
fields join back into a model string via the shared
:mod:`klea_utils.ui.model_config` helpers.  The fields are seeded from the
effective (precedence-resolved) models with their provenance, so an inherited
model is shown as it will actually be used; Save persists every shown
modifiable role as a per-chat override (promoting a genuine change into the
session defaults so new chats inherit it), Reset clears one role's override,
and Use-for-all copies a model onto the other modifiable roles of the same
kind.  Catalogue providers/models and the stored credentials are fetched
through the same shared helpers the web dialog uses.

File: klea_utils/ui/tui/components/model_dialog.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.suggester import Suggester
from textual.widgets import Button, Collapsible, Input, Select

from klea_utils.api.sse import (
    fetch_active_models,
    fetch_catalogue_capabilities,
    fetch_credentials,
)
from klea_utils.llm import (
    HUGGINGFACE_DEFAULT_INFERENCE_PROVIDER,
    HUGGINGFACE_PROVIDER,
    PROVIDERS_WITHOUT_CUSTOM_URL,
)
from klea_utils.ui.model_config import (
    TONE_ERROR,
    CatalogueCache,
    ModelOrigin,
    build_model_string,
    capability_note,
    clear_role,
    credential_display,
    live_info,
    parse_model_origin,
    reasoning_effort_options,
    role_label,
    save_roles,
    use_for_all_targets,
)
from klea_utils.ui.tui.components.credentials_dialog import (
    CredentialsDialog,
    CredentialsResult,
)
from klea_utils.ui.tui.components.selectable import SelectableStatic

from .buttons import action_button

logger = logging.getLogger(__name__)

#: Backend choices for a HuggingFace model (label, value).
_HF_BACKENDS: list[tuple[str, str]] = [
    ("Hosted (inference providers)", "endpoint"),
    ("Local (downloads the model)", "local"),
]


@dataclass(frozen=True)
class ModelResult:
    """Outcome of the model dialog.

    :param saved: The ``(role, model)`` pairs persisted before the dialog
        closed.
    :param changed: Whether anything changed (a saved model or a credential),
        so the app re-fetches the active models and re-evaluates gating.
    :param chat_id: The chat the dialog edited, so the app refreshes that
        chat's cache even if the active session changed meanwhile.
    """

    saved: list[tuple[str, str]] = field(default_factory=list)
    changed: bool = False
    chat_id: str = ""


class _CatalogueSuggester(Suggester):
    """Inline completion over a dynamic catalogue list.

    The option list is read through *options* on every keystroke (so it tracks
    a changed provider); caching is disabled for that reason.
    """

    def __init__(self, options: Callable[[], list[str]]) -> None:
        """Store the option provider.

        :param options: Returns the current suggestion options.
        """
        super().__init__(use_cache=False)
        self._options = options

    async def get_suggestion(self, value: str) -> str | None:
        """Return the first option starting with *value* (case-insensitive)."""
        if not value:
            return None
        folded = value.casefold()
        for option in self._options():
            if option.casefold().startswith(folded) and option.casefold() != folded:
                return option
        return None


class ModelDialog(ModalScreen[ModelResult | None]):
    """Per-role model editor for the active chat."""

    DEFAULT_CSS = """
    ModelDialog {
        align: center middle;
    }
    ModelDialog > VerticalScroll {
        width: 90%;
        max-width: 90;
        height: auto;
        max-height: 90%;
        border: thick $primary;
        background: $surface;
        padding: 1 2;
    }
    ModelDialog Input {
        width: 100%;
    }
    /* The per-role button row is a Horizontal, which otherwise defaults to
     * height: 1fr and balloons each role panel open. */
    ModelDialog Collapsible Horizontal {
        height: auto;
    }
    ModelDialog Collapsible > Contents {
        padding: 1 0 0 1;
    }
    ModelDialog #model-actions {
        height: auto;
        align-horizontal: right;
        padding-top: 1;
    }
    ModelDialog #model-actions Button {
        margin-left: 1;
    }
    """

    BINDINGS: ClassVar[list[Binding]] = [Binding("escape", "cancel", "Close")]

    def __init__(
        self,
        *,
        server_url: str,
        user_id: str,
        chat_id: str,
        info: dict[str, dict[str, Any]],
        id: str | None = None,
    ) -> None:
        """Build the dialog for the chat's current model config.

        :param server_url: Base URL of the backend API server.
        :param user_id: Opaque persistent user identifier.
        :param chat_id: The active chat id.
        :param info: The resolved model config per role.
        :param id: Optional DOM id for the screen.
        """
        super().__init__(id=id)
        self._server_url = server_url
        self._user_id = user_id
        self._chat_id = chat_id
        self._info = dict(info)
        self._roles = list(info.keys())
        self._catalogue = CatalogueCache(server_url, user_id)
        self._providers: list[str] = []
        #: Per-role catalogue capabilities, ``{role: {model: capabilities}}``.
        self._capabilities: dict[str, dict[str, dict[str, Any]]] = {}
        self._stored_by_scope: dict[tuple[str, str], dict[str, Any]] = {}
        self._credentials_changed = False
        self._origins: dict[str, ModelOrigin] = {
            role: parse_model_origin(self._model_of(role)) for role in self._roles
        }

    def compose(self) -> ComposeResult:
        """Compose the per-role editors and the action row."""
        with VerticalScroll(id="model-body"):
            yield SelectableStatic("Models for this chat", id="model-title")
            for role in self._roles:
                yield self._role_collapsible(role)
            with Horizontal(id="model-actions", classes="actions"):
                yield action_button("Manage API keys", id="model-keys")
                yield action_button("Close", id="model-close", variant="default")
                yield action_button("Save", id="model-save", variant="primary")

    def on_mount(self) -> None:
        """Set field visibility, credential status and load the effective models."""
        for role in self._roles:
            self._update_visibility(role)
        self._refresh_credentials()
        self._initialise()

    @work
    async def _initialise(self) -> None:
        """Seed the fields from the effective models, then load the catalogue.

        The constructor's *info* may be a stale snapshot, so the fields are
        re-seeded from the server's resolved per-role config before the user
        can edit them.  This is what makes a later save compare against the
        *effective* model rather than a snapshot that may never have shown the
        inherited value.
        """
        await self._reload_info()
        await self._load_catalogue()

    # -- composition helpers ---------------------------------------------

    def _model_of(self, role: str) -> str:
        """Return the role's saved model string."""
        return str((self._info.get(role) or {}).get("model", "") or "")

    def _modifiable(self, role: str) -> bool:
        """Return whether the role's model may be edited."""
        return bool((self._info.get(role) or {}).get("modifiable", True))

    def _credential_of(self, role: str) -> dict[str, Any]:
        """Return the role's saved credential block (or an empty dict)."""
        cred = (self._info.get(role) or {}).get("credential")
        return cred if isinstance(cred, dict) else {}

    def _same_kind(self, role: str) -> list[str]:
        """Return the other modifiable roles of the same model kind."""
        cfg = self._info.get(role) or {}
        kind = cfg.get("model_type", "text_generation")
        return [
            other
            for other, other_cfg in self._info.items()
            if other != role
            and other_cfg.get("modifiable", True)
            and other_cfg.get("model_type", "text_generation") == kind
        ]

    def _role_collapsible(self, role: str) -> Collapsible:
        """Build one role's editor."""
        origin = self._origins[role]
        modifiable = self._modifiable(role)
        provider = Input(
            value=origin.provider,
            placeholder="provider",
            id=self._dom_id("provider", role),
        )
        provider.suggester = _CatalogueSuggester(lambda: self._providers)
        model = Input(
            value=origin.model, placeholder="model", id=self._dom_id("model", role)
        )
        model.suggester = _CatalogueSuggester(
            lambda r=role: self._catalogue.models_for(self._provider_of(r))
        )
        backend = Select(
            _HF_BACKENDS,
            value=origin.backend,
            allow_blank=False,
            id=self._dom_id("backend", role),
        )
        inference = Input(
            value=origin.inference_provider,
            placeholder="inference provider",
            id=self._dom_id("inference", role),
        )
        inference.suggester = _CatalogueSuggester(
            lambda: [HUGGINGFACE_DEFAULT_INFERENCE_PROVIDER]
        )
        url = Input(
            value=origin.url, placeholder="custom URL", id=self._dom_id("url", role)
        )
        cred = SelectableStatic("", id=self._dom_id("cred", role), markup=False)
        origin = SelectableStatic("", id=self._dom_id("origin", role), markup=False)
        caps = SelectableStatic("", id=self._dom_id("caps", role), markup=False)
        effort = Select(
            [("(default)", "")],
            value="",
            allow_blank=False,
            id=self._dom_id("effort", role),
        )
        children: list[Any] = [
            provider,
            model,
            caps,
            effort,
            backend,
            inference,
            url,
            cred,
            origin,
        ]
        if not modifiable:
            for widget in (provider, model, backend, inference, url):
                widget.disabled = True
            effort.disabled = True
            children.append(SelectableStatic("Locked by administrator", markup=False))
        else:
            buttons: list[Button] = []
            if len(self._same_kind(role)) >= 1:
                buttons.append(
                    action_button("Use for all roles", id=self._dom_id("useall", role))
                )
            buttons.append(action_button("Reset", id=self._dom_id("reset", role)))
            children.append(Horizontal(*buttons, classes="actions"))
        return Collapsible(*children, title=role_label(role), collapsed=False)

    @staticmethod
    def _dom_id(kind: str, role: str) -> str:
        """Return the DOM id for *kind* on *role*."""
        return f"model-{kind}-{role}"

    def _field(self, kind: str, role: str) -> Any:
        """Return the widget for *kind* on *role*."""
        return self.query_one(f"#{self._dom_id(kind, role)}")

    def _provider_of(self, role: str) -> str:
        """Return the role's current provider field value."""
        return str(self._field("provider", role).value or "").strip()

    def _current_model(self, role: str) -> str:
        """Return the role's model string built from its current fields."""
        return build_model_string(
            self._provider_of(role),
            str(self._field("model", role).value or ""),
            url=str(self._field("url", role).value or ""),
            backend=str(self._field("backend", role).value or "endpoint"),
            inference_provider=str(self._field("inference", role).value or ""),
            variant=self._effort_of(role),
            original=self._origins[role],
        )

    def _effort_of(self, role: str) -> str:
        """Return the role's chosen reasoning effort (empty when unset)."""
        return str(self._field("effort", role).value or "").strip()

    def _capabilities_of(self, role: str) -> dict[str, Any]:
        """Return the catalogue capabilities of the role's current model.

        An uncatalogued provider or model yields an empty mapping, so the
        caller can hide both capability widgets.
        """
        catalogued = self._capabilities.get(role) or {}
        model = str(self._field("model", role).value or "").strip()
        capabilities = catalogued.get(model)
        return capabilities if isinstance(capabilities, dict) else {}

    def _update_capability_widgets(self, role: str) -> None:
        """Show the role's capability note and its advertised efforts.

        Both widgets stay hidden when the model is not catalogued, so an
        unknown model is presented exactly as it was before.
        """
        capabilities = self._capabilities_of(role)
        self._field("caps", role).update(capability_note(capabilities))
        efforts = reasoning_effort_options(capabilities)
        _saved_variant = self._origins[role].variant if self._origins[role] else ""
        if _saved_variant and _saved_variant not in efforts:
            efforts = [*efforts, _saved_variant]
        values = ["", *efforts]
        current = self._effort_of(role)
        if not current or current not in values:
            current = _saved_variant
        if current not in values:
            current = ""
        options: list[tuple[str, str]] = [("(default)", "")]
        options.extend((effort, effort) for effort in efforts)
        effort_select = self._field("effort", role)
        effort_select.value = ""
        effort_select.set_options(options)
        effort_select.value = current
        self._update_visibility(role)
        # A saved variant keeps the selector visible even when the catalogue
        # advertises no efforts, so the user can see and clear it.
        effort_select.display = bool(efforts)
        logger.debug(f"model dialog: {role = }\n{efforts = }\n{current = }")

    # -- reactivity -------------------------------------------------------

    def _update_visibility(self, role: str) -> None:
        """Show the custom URL or the HuggingFace fields for the role."""
        provider = self._provider_of(role).lower()
        is_hf = provider == HUGGINGFACE_PROVIDER
        backend = self._field("backend", role)
        inference = self._field("inference", role)
        url = self._field("url", role)
        backend.display = is_hf
        inference.display = is_hf and (backend.value or "endpoint") != "local"
        url.display = not is_hf and provider not in PROVIDERS_WITHOUT_CUSTOM_URL
        capabilities = self._capabilities_of(role)
        self._field("caps", role).display = bool(capability_note(capabilities))
        self._field("effort", role).display = bool(
            reasoning_effort_options(capabilities)
        )

    def _refresh_credentials(self) -> None:
        """Update every role's credential status and model-provenance label."""
        for role in self._roles:
            text, tone = credential_display(
                self._current_model(role),
                self._credential_of(role),
                self._stored_by_scope,
            )
            label = self._field("cred", role)
            label.update(text)
            label.set_class(tone == TONE_ERROR, "model-cred-error")
            self._field("origin", role).update(self._origin_text(role))

    def _origin_text(self, role: str) -> str:
        """Return the label naming the layer the role's model comes from.

        Reports a chat override, an inherited session default, or the plain
        default, and flags an unsaved edit -- so an inherited value can be
        told apart from a pinned one.
        """
        cfg = self._info.get(role) or {}
        if cfg.get("overridden"):
            text = "Chat override"
        elif cfg.get("session_overridden"):
            text = "Inherited from session default"
        else:
            text = "Default (inherited)"
        if self._current_model(role) != self._model_of(role):
            text += " (unsaved change)"
        return text

    async def _load_catalogue(self) -> None:
        """Fetch the catalogue providers/models, capabilities and credentials."""
        self._providers = await self._catalogue.providers()
        for role in self._roles:
            provider = self._provider_of(role)
            if provider:
                await self._catalogue.load_models(provider)
                await self._load_capabilities(role)
        stored = await fetch_credentials(self._server_url, self._user_id)
        self._stored_by_scope = {
            (str(c.get("provider", "")), str(c.get("endpoint", "") or "")): c
            for c in stored
        }
        self._refresh_credentials()

    async def _load_capabilities(self, role: str) -> None:
        """Fetch the role's provider capabilities and refresh its widgets."""
        provider = self._provider_of(role)
        if not provider:
            return
        capabilities = await fetch_catalogue_capabilities(
            self._server_url, self._user_id, provider
        )
        self._capabilities[role] = dict(capabilities or {})
        logger.debug(
            f"model dialog: {role = } {provider = }\n"
            f"{len(self._capabilities[role])} catalogued model(s)"
        )
        self._update_capability_widgets(role)

    async def _reload_info(self) -> None:
        """Re-fetch the active models and reset the fields from them."""
        info = await fetch_active_models(self._server_url, self._user_id, self._chat_id)
        if info:
            self._info = info
        else:
            self.notify(
                "Could not fetch the active models; showing the last known "
                "configuration.",
                severity="warning",
            )
            return
        for role in self._roles:
            origin = parse_model_origin(self._model_of(role))
            self._origins[role] = origin
            self._set_fields(role, origin)
        self._refresh_credentials()

    def _set_fields(self, role: str, origin: ModelOrigin) -> None:
        """Set *role*'s fields from *origin*."""
        self._field("provider", role).value = origin.provider
        self._field("model", role).value = origin.model
        self._field("url", role).value = origin.url
        self._field("backend", role).value = origin.backend
        self._field("inference", role).value = origin.inference_provider
        self._update_capability_widgets(role)
        # ``_update_capability_widgets`` preserves the target's existing effort,
        # so a variant propagated by use-for-all would be dropped on a role that
        # already holds one; assign the origin's effort explicitly.  The rebuild
        # above appended it to the options, so the value is always valid.
        self._field("effort", role).value = origin.variant

    def on_input_changed(self, event: Input.Changed) -> None:
        """React to a field edit (visibility, credentials, provider models)."""
        parsed = self._parse_id(event.input.id)
        if parsed is None:
            return
        kind, role = parsed
        if kind == "provider":
            self._update_visibility(role)
            self._load_provider_models(role)
        elif kind == "model":
            self._update_capability_widgets(role)
        self._refresh_credentials()

    def on_select_changed(self, event: Select.Changed) -> None:
        """React to the HuggingFace backend or the reasoning-effort change."""
        parsed = self._parse_id(event.select.id)
        if parsed is None:
            return
        kind, role = parsed
        if kind == "backend":
            self._update_visibility(role)
            self._refresh_credentials()
        elif kind == "effort":
            self._refresh_credentials()

    def _parse_id(self, widget_id: str | None) -> tuple[str, str] | None:
        """Split a ``model-<kind>-<role>`` id, or return ``None``."""
        if not widget_id or not widget_id.startswith("model-"):
            return None
        parts = widget_id.split("-", 2)
        if len(parts) != 3:
            return None
        return parts[1], parts[2]

    @work
    async def _load_provider_models(self, role: str) -> None:
        """Load (and cache) the provider's catalogue models and capabilities."""
        provider = self._provider_of(role)
        if provider:
            await self._catalogue.load_models(provider)
            await self._load_capabilities(role)

    # -- actions ----------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Dispatch the dialog's buttons."""
        button_id = event.button.id or ""
        if button_id == "model-close":
            self.action_cancel()
            return
        if button_id == "model-save":
            self._save()
            return
        if button_id == "model-keys":
            self._open_credentials()
            return
        parsed = self._parse_id(button_id)
        if parsed is None:
            return
        kind, role = parsed
        if kind == "reset":
            self._reset(role)
        elif kind == "useall":
            self._use_for_all(role)

    def action_cancel(self) -> None:
        """Dismiss without saving models (credentials may have changed)."""
        self.dismiss(
            ModelResult(
                changed=self._credentials_changed,
                chat_id=self._chat_id,
            )
        )

    @work
    async def _save(self) -> None:
        """Persist every shown modifiable role and close the dialog.

        Every role is written as a per-chat override, so this chat keeps its
        selection when another chat later changes the session default; only a
        genuine change is promoted into that default for new chats.
        """
        role_values = {
            role: self._current_model(role)
            for role in self._roles
            if self._modifiable(role)
        }
        outcome = await save_roles(
            self._server_url,
            self._user_id,
            self._chat_id,
            session_scope=False,
            info=self._info,
            role_values=role_values,
        )
        if not outcome.ok:
            self.notify(
                f"Failed to save the model for {outcome.failed_role}.",
                severity="error",
            )
            return
        logger.debug(f"model dialog: saved {outcome.saved = }")
        self.dismiss(
            ModelResult(
                saved=outcome.saved,
                changed=bool(outcome.saved) or self._credentials_changed,
                chat_id=self._chat_id,
            )
        )

    @work
    async def _reset(self, role: str) -> None:
        """Clear one role's override and reload the inherited model."""
        ok = await clear_role(
            self._server_url,
            self._user_id,
            self._chat_id,
            session_scope=False,
            role=role,
        )
        if not ok:
            self.notify("Failed to reset the model.", severity="error")
            return
        logger.debug(f"model dialog: reset {role = }")
        await self._reload_info()

    def _use_for_all(self, role: str) -> None:
        """Copy this role's model onto the other same-kind roles."""
        value = self._current_model(role)
        applied = use_for_all_targets(self._info, role, value)
        for target in applied:
            origin = parse_model_origin(value)
            self._origins[target] = origin
            self._set_fields(target, origin)
            self._load_provider_models(target)
        logger.debug(f"model dialog: use for all {role = }\n{list(applied) = }")
        self._refresh_credentials()

    def _open_credentials(self) -> None:
        """Open the credentials dialog for the (live) required scopes."""
        role_values = {role: self._current_model(role) for role in self._roles}
        self.app.push_screen(
            CredentialsDialog(
                server_url=self._server_url,
                user_id=self._user_id,
                info=live_info(self._info, role_values, self._stored_by_scope),
            ),
            callback=self._after_credentials,
        )

    def _after_credentials(self, result: CredentialsResult | None) -> None:
        """Refresh the credential statuses when keys changed.

        :param result: The credentials dialog's result, or ``None``.
        """
        if result and result.changed:
            self._credentials_changed = True
            self._reload_credentials()

    @work
    async def _reload_credentials(self) -> None:
        """Re-fetch the stored credentials and the active models."""
        stored = await fetch_credentials(self._server_url, self._user_id)
        self._stored_by_scope = {
            (str(c.get("provider", "")), str(c.get("endpoint", "") or "")): c
            for c in stored
        }
        # Re-fetch the active models too: a stored key changes the resolved
        # credential ``source`` per role (used by the send gating).
        info = await fetch_active_models(self._server_url, self._user_id, self._chat_id)
        if info:
            self._info = info
        self._refresh_credentials()
