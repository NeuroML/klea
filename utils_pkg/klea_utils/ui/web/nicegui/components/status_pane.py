#!/usr/bin/env python3
"""
Status pane component: the right drawer with chat state details.

Shows the chat name, per-role model summary (with a settings button
opening the model-config dialog), token usage totals, and the
per-node status sections streamed by the graph.  Everything up to (and
including) the token usage stays visible: it is a sticky header, so the state
sections below scroll under it (mirroring the TUI status panel).

File: klea_utils/ui/web/nicegui/components/status_pane.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import logging
from datetime import datetime
from typing import Any

from nicegui import ui

from klea_utils.llm import missing_required_roles, parse_model_name
from klea_utils.ui.glyphs import UNICODE_GLYPHS, role_marker
from klea_utils.ui.linkify import linkify_md
from klea_utils.ui.state import (
    ChatData,
    chats,
    format_token_usage_compact,
    format_token_usage_lines,
    missing_credentials,
)
from klea_utils.ui.status_layout import section_budget_lines
from klea_utils.ui.web.nicegui.components.context import PageContext

logger = logging.getLogger(__name__)


def attach_status_pane(ctx: PageContext) -> None:
    """Build the right drawer (status pane) and register its refresh.

    Must be called with ``ctx.model_config_dialog`` already registered
    (by :func:`model_dialog.attach_model_info`), since the pane's
    settings button invokes it.

    :param ctx: The shared page context; ``refresh_status_pane`` is
        set here.
    """
    with (
        ui.right_drawer(value=True)
        .props("width=420 bordered")
        .classes("overflow-y-auto overflow-x-hidden status-pane")
    ):
        # TODO(perf): each refresh rebuilds the sticky header and every
        # section body from scratch, even when only one section changed.  A
        # per-section content signature (the approach of the TUI's
        # ``status_panel.py::_reconcile_sections``) would keep unchanged
        # sections mounted instead of recreating them.  Deferred until the web
        # UI has been profiled; no behavioural change intended here.
        @ui.refreshable
        def _status_pane() -> None:
            """Render the sticky header, then the state sections below it.

            The app-defined context controls (mode/access) render even before a
            chat exists, so they can be set before the first message; they
            attach to the chat once it is created.
            """
            current_chat: ChatData | dict[Any, Any] = (
                chats.get(f"{ctx.user_id}:{ctx.chat_id}") or {}
            )
            chat_scope = bool(current_chat)
            if current_chat:
                model_info = current_chat.get("model_info", {})
                scope_label = current_chat.get("name", "") or "Models"
            else:
                model_info = ctx.session_model_info
                scope_label = "Default models"

            missing_models = missing_required_roles(model_info)
            missing_providers = sorted(
                {
                    (model_info[role].get("credential") or {}).get("provider", "")
                    for role in missing_credentials(model_info)
                }
                - {""}
            )
            needs_attention = bool(missing_models or missing_providers)
            logger.debug(
                f"{ctx.chat_id = }\n{missing_models = }\n{missing_providers = }"
            )

            # Sticky header: stays visible while the state sections scroll.
            with ui.column().classes(
                "w-full gap-0 p-2 sticky top-0 z-20 status-pane-header"
            ):
                # App-defined context slots (e.g. operating-mode and
                # tool-access selectors, ADR-0030/ADR-0037).
                for render in ctx.status_extras:
                    render()

                # The scope row (chat name + settings) is the Models group's
                # collapsible header, so the whole group toggles from one line.
                with ui.expansion().classes("w-full text-xs models-group") as models:
                    with (
                        models.add_slot("header"),
                        ui.row().classes("items-center w-full no-wrap py-1"),
                    ):
                        with ui.label(scope_label).classes("text-sm font-bold mb-0"):
                            created = current_chat.get("created", 0)
                            if created:
                                ui.tooltip(
                                    "Created: "
                                    + datetime.fromtimestamp(created)
                                    .astimezone()
                                    .strftime("%a %d %b %Y at %X")
                                )
                        ui.space()
                        gear = (
                            ui.button(
                                icon="settings",
                                on_click=ctx.model_config_dialog,
                            )
                            .props("flat dense round")
                            .classes("text-sm icon-btn")
                        )
                        if needs_attention:
                            gear.classes("model-btn--attention")
                        with gear:
                            ui.tooltip(
                                "Choose models"
                                + (" - configuration needed" if needs_attention else "")
                            )
                    if model_info:
                        tooltip_parts: list[str] = []
                        with ui.element("ul").classes("models-list"):
                            for role, cfg in model_info.items():
                                raw = cfg.get("model", "")
                                provider = cfg.get("provider", "")
                                required = cfg.get("required", True)
                                if not raw:
                                    # No model set for this role -- show a
                                    # clear placeholder so the user knows it is
                                    # missing.
                                    display_short = "Not set"
                                    required_mark = " (required)" if required else ""
                                    tooltip_short = f"Not set{required_mark}"
                                else:
                                    display_short = (
                                        parse_model_name(raw).model_name or raw
                                    )
                                    if provider:
                                        tooltip_short = f"{display_short} ({provider})"
                                    else:
                                        tooltip_short = display_short
                                    credential = cfg.get("credential") or {}
                                    if credential.get("requires_key"):
                                        if credential.get("source") == "none":
                                            tooltip_short += " [no API key]"
                                        elif credential.get("source") == "user":
                                            tooltip_short += (
                                                f" [key {credential.get('masked', '')}]"
                                            )
                                if cfg.get("overridden"):
                                    tooltip_short += (
                                        " [Chat]" if chat_scope else " [Default]"
                                    )
                                if chat_scope and cfg.get("session_overridden"):
                                    tooltip_short += " [Default]"
                                with ui.element("li"):
                                    ui.label(
                                        f"{role.capitalize()}: "
                                        f"{provider or '(unknown)'}"
                                    )
                                    ui.label(display_short).classes("pl-4")
                                tooltip_parts.append(
                                    f"{role.capitalize()}: {tooltip_short}"
                                )
                            if tooltip_parts:
                                ui.tooltip("\n".join(tooltip_parts)).classes(
                                    "model-tooltip"
                                )
                    else:
                        ui.label("Model information is loading...").classes(
                            "text-xs text-grey-5"
                        )
                # Two-way binding keeps the open state across pane refreshes.
                models.bind_value(ctx, "status_models_expanded")

                if missing_models:
                    ui.label(
                        "Select a model to start: "
                        + ", ".join(role.capitalize() for role in missing_models)
                    ).classes("text-xs text-negative")
                elif missing_providers:
                    ui.label(
                        "Add an API key for: " + ", ".join(missing_providers)
                    ).classes("text-xs text-negative")

                if not chat_scope:
                    ui.label(
                        "State updates will appear here once you send a message"
                    ).classes("text-sm text-grey-5 mt-2")
                    return

                # The usage group follows the Models expansion directly: no
                # separator is mounted between them.  The single separator in
                # this column closes the usage area (see the end of the block),
                # keeping the state sections' divider under the sticky header.
                token_usage = current_chat.get("token_usage", {})
                if any(token_usage.values()):
                    total_line = format_token_usage_compact(token_usage)
                    by_model = current_chat.get("token_usage_by_model") or {}
                    from klea_utils.ui.state import group_usage_by_model

                    tree = group_usage_by_model(by_model)
                    if tree:
                        # The usage group mirrors the Models collapsible: the
                        # total line is the header and, in the body, one item
                        # per provider holds the per-model usage entries nested
                        # beneath it, using the shared list styling.  The
                        # grouping (and the ``(default)`` effort label for keys
                        # without a variant) comes from the shared helper, so
                        # the web and TUI panes render the same tree.  Each
                        # model's reasoning effort sits under the model and its
                        # input and output totals one indent level deeper.
                        with ui.expansion().classes(
                            "w-full text-xs usage-group"
                        ) as usage_expansion:
                            with (
                                usage_expansion.add_slot("header"),
                                ui.row().classes("items-center w-full no-wrap py-1"),
                            ):
                                ui.label(total_line).classes("text-xs mb-0")
                            with ui.element("ul").classes("models-list"):
                                for provider, models in tree.items():
                                    with ui.element("li"):
                                        ui.label(provider).classes("text-xs")
                                        with ui.element("ul").classes("models-sublist"):
                                            for model, efforts in models.items():
                                                with ui.element("li"):
                                                    ui.label(model).classes(
                                                        "text-xs pl-4"
                                                    )
                                                    for effort in efforts:
                                                        model_usage = efforts[effort]
                                                        ui.label(effort).classes(
                                                            "text-xs pl-4"
                                                        )
                                                        in_line, out_line = (
                                                            format_token_usage_lines(
                                                                model_usage
                                                            )
                                                        )
                                                        ui.label(in_line).classes(
                                                            "pl-8"
                                                        )
                                                        ui.label(out_line).classes(
                                                            "pl-8"
                                                        )
                        # A state key distinct from the models group, so the
                        # two expansions toggle independently.
                        usage_expansion.bind_value(ctx, "status_usage_expanded")
                    else:
                        ui.label(total_line).classes("text-xs mb-0")
                ui.separator().classes("my-0.5")

            # The state sections scroll under the sticky header: the divider
            # (``ui.separator()`` above, the last element of the sticky column)
            # closes the static usage area, so this column starts directly with
            # the plan content and the usage rows emit no trailing blank.
            _role_classes = {
                "ok": "text-green",
                "error": "text-red",
                "current": "font-bold",
                "pending": "text-grey-6",
            }

            def _role_class(role: object) -> str:
                """Return the CSS class for a block/item role (empty if unknown).

                Unknown roles degrade to the default text colour instead of
                raising, so new emitter roles still render.
                """
                if isinstance(role, str):
                    return _role_classes.get(role, "")
                return ""

            def _text_label(text: object, classes: str) -> object:
                """Create a plain label for *text*, styled by *classes*."""
                return ui.label(str(text)).classes(f"text-xs w-full {classes}".strip())

            def _block_widgets(block: object) -> list:
                """Render one content block into widgets, never raising.

                Supported kinds are ``items``, ``fields`` and ``text``; any
                unknown kind (or malformed block) degrades to plain text and
                empty items are skipped without dropping the rest.
                """
                if not isinstance(block, dict):
                    text = str(block) if block else ""
                    return [_text_label(text, "")] if text else []
                kind = block.get("type") or block.get("kind") or "text"
                role = _role_class(block.get("role"))
                widgets: list = []
                if kind == "items":
                    rendered_items: list[tuple[str, str]] = []
                    for item in block.get("items") or ():
                        if isinstance(item, dict):
                            item_role = item.get("role")
                            text = str(item.get("text") or item.get("label") or "")
                            classes = _role_class(item_role)
                        else:
                            item_role = None
                            text = str(item) if item else ""
                            classes = ""
                        if text:
                            marker = role_marker(UNICODE_GLYPHS, item_role)
                            rendered_items.append((f"{marker} {text}", classes))
                    # Separate consecutive items with a bottom margin on every
                    # item but the last: no space before the first, none after
                    # the last, and no extra spacer elements.
                    # A ``compact`` layout suppresses the margin; any other
                    # or absent value falls back to the spaced default.
                    layout = block.get("layout", "spaced")
                    last_index = len(rendered_items) - 1
                    for index, (label, item_classes) in enumerate(rendered_items):
                        spacing = (
                            "mb-2" if index < last_index and layout != "compact" else ""
                        )
                        joined = " ".join(
                            part for part in (item_classes, spacing) if part
                        )
                        widgets.append(_text_label(label, joined))
                    return widgets
                if kind == "fields":
                    fields = block.get("fields") or {}
                    if isinstance(fields, dict):
                        for label, value in fields.items():
                            widgets.append(_text_label(f"{label}: {value}", role))
                    return widgets
                text = block.get("text")
                if text is None:
                    text = block.get("content") or ""
                return [_text_label(text, role)] if text else []

            with ui.column().classes("w-full gap-0 px-2 pb-2"):
                sections = current_chat.get("state_sections", {})
                if not sections:
                    ui.label("State updates will appear here").classes(
                        "text-sm text-grey-5"
                    )
                    return
                for node_label, section in sections.items():
                    with (
                        ui.element("details")
                        .props("open")
                        .classes("status-entry mb-2 w-full")
                    ):
                        with (
                            ui.element("summary").classes(
                                "text-xs font-bold cursor-pointer w-full"
                            ),
                            ui.row().classes("w-full flex-nowrap items-center"),
                        ):
                            # ``whitespace-pre-line`` keeps the newline the plan
                            # heading uses to put the goal on its own line
                            # (``PlanSchema.status_heading``); HTML would
                            # otherwise collapse it to a single line.
                            heading_label = ui.label(
                                section.get("heading", node_label)
                            ).classes("whitespace-pre-line")
                            if node_label == "plan":
                                # The plan heading carries one metrics row, up
                                # to three wrapped goal lines (the first seeded
                                # verbatim by an optional prefix) and one slack
                                # row for padding: a five-row budget.  The
                                # explicit ``line-height`` makes that budget
                                # deterministic (the drawer is a fixed 420px),
                                # so a pathological heading cannot grow the
                                # sticky header; the literal ASCII ``...`` from
                                # the wrapper lands on the last painted row.
                                # No scroll or overflow element is added inside
                                # <summary> -- the drawer keeps the only pane
                                # scroll -- and no browser ellipsis (U+2026, not
                                # ASCII) is used.
                                heading_label.style(
                                    "line-height: 1.25rem;"
                                    " max-height: 6.25rem;"
                                    " overflow: hidden"
                                )
                        # The body is capped from its own content by the shared
                        # helper, so one long section (the plan, a busy tool
                        # round) scrolls inside itself instead of growing the
                        # pane; the drawer's own ``overflow-y-auto`` stays
                        # authoritative for the pane.  ``.style()`` is used for
                        # this one inline value because the budget is per
                        # section and the class sheet cannot express it.
                        budget = section_budget_lines(section)
                        with (
                            ui.column()
                            .classes("status-entry-body w-full gap-0")
                            .style(f"max-height: {budget}rem")
                        ):
                            content = section.get("content")
                            rendered = False
                            if content:
                                blocks = (
                                    content
                                    if isinstance(content, (list, tuple))
                                    else [content]
                                )
                                for block in blocks:
                                    if _block_widgets(block):
                                        rendered = True
                            display = section.get("display", "")
                            if not rendered and display:
                                if section.get("preformatted"):
                                    # Aligned/literal content (e.g. the plan): a
                                    # plain code block, so columns line up and
                                    # ``_``/``*`` in tool names are not parsed as
                                    # markdown.  No language is passed (no syntax
                                    # highlighting), and
                                    # ``nicegui-code-noformat`` strips the code-box
                                    # styling.
                                    ui.code(display, language=None).classes(
                                        "text-xs w-full nicegui-code-noformat"
                                    )
                                else:
                                    ui.markdown(linkify_md(display)).classes(
                                        "text-xs w-full"
                                    )
                            summary = section.get("summary", "")
                            if summary and not rendered and not display:
                                ui.label(summary).classes(
                                    "text-xs text-grey-6 mb-1 w-full"
                                )
                            details = section.get("details", {})
                            if details:
                                # Eval-only detail keys (ADaPT retry budgets)
                                # ride the payload so the harness can read them,
                                # but the pane must not show them
                                # (``devdocs/system/streams.md``).
                                # ``visible_details`` also prunes the empty
                                # containers they leave behind, so a section
                                # that is all bookkeeping prints no ``{}``.
                                from klea_utils.ui.inspect_format import (
                                    visible_details,
                                )

                                shown = visible_details(details)
                                if shown:
                                    with ui.element("details").classes(
                                        "status-details text-xs text-grey-5 "
                                        "cursor-pointer w-full"
                                    ):
                                        with ui.element("summary").classes(
                                            "text-xs w-full"
                                        ):
                                            ui.label("View details")
                                        ui.code(
                                            json.dumps(shown, indent=2),
                                            language="json",
                                        ).classes("text-xs")

        _status_pane()
        ctx.refresh_status_pane = _status_pane.refresh
