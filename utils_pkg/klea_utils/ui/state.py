#!/usr/bin/env python3
"""
In-memory chat state shared by the Klea frontends.

Framework-agnostic session-state store for the web (NiceGUI) and terminal
(Textual) clients: the per-chat ``ChatData`` cache and the helpers that
operate on it (create-or-get, sorting, choice resolution, credential checks).
Keyed by ``{user_id}:{chat_id}`` so colliding chat_ids across different users
do not interfere.

File: klea_utils/ui/state.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from collections.abc import Container, Mapping
from datetime import datetime
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict

from klea_utils.api.hitl import render_interrupt_response
from klea_utils.content_blocks import ContentBlock
from klea_utils.llm import parse_model_name

logger = logging.getLogger(__name__)


class ChatIndicator(NamedTuple):
    """A chat row's avatar indicator (see :func:`chat_indicator`).

    :param kind: ``"spinner"`` (a running run) or ``"icon"``.
    :param icon: Material Icons name when :attr:`kind` is ``"icon"``.
    :param classes: Extra CSS classes (sizing / colour) for the widget.
    """

    kind: Literal["spinner", "icon"]
    icon: str
    classes: str


def chat_indicator(
    *,
    streaming: bool,
    awaiting: bool,
    pinned: bool,
    active: bool,
    active_elsewhere: bool = False,
    open_elsewhere: bool = False,
) -> ChatIndicator:
    """Return the avatar indicator for a chat row.

    The avatar cell is the only ``QItemSection`` Quasar keeps visible when the
    chat drawer is collapsed to its mini rail, so the running / awaiting state
    and the active marker live there (the row's name label is hidden when
    collapsed).  All icon names are Material Icons (the set NiceGUI/Quasar
    loads).

    Precedence: streaming > awaiting input > active elsewhere > open
    elsewhere > pinned > plain history.  The currently shown chat is marked
    with the theme's primary colour; a chat running in another session
    (another browser tab or a TUI) is flagged so it is visible without
    claiming local streaming, and a chat merely open in another session gets
    its own marker.

    :param streaming: Whether the chat has an active run owned by this page.
    :param awaiting: Whether the chat is paused at a HITL interrupt.
    :param pinned: Whether the chat is pinned.
    :param active: Whether this is the currently shown chat.
    :param active_elsewhere: Whether the chat has an active run owned by
        another session (this page's own ``streaming`` stays ``False``).
    :param open_elsewhere: Whether the chat is open in another client
        session (presence), distinct from a live run.
    :returns: The :class:`ChatIndicator` to render.
    """
    primary = " text-primary" if active else ""
    if streaming:
        return ChatIndicator("spinner", "", f"w-4 h-4{primary}")
    if awaiting:
        return ChatIndicator("icon", "help_outline", "text-amber")
    if active_elsewhere:
        return ChatIndicator("icon", "sync", "text-warning animate-spin")
    if open_elsewhere:
        return ChatIndicator("icon", "devices", "text-warning")
    icon = "push_pin" if pinned else "history"
    return ChatIndicator("icon", icon, primary.strip())


class MessageData(TypedDict):
    """A single rendered chat message.

    ``role`` is ``"user"``, ``"agent"``, ``"tool"``, ``"plan"`` or ``"notice"``;
    ``header`` is an optional small title (used by tool blocks, plan entries and
    notices).  Tool messages add the mime/display/data/meta fields used by the
    chat-bubble renderer, plus ``is_error`` for an errored tool result (styled by
    the renderer).  A ``plan`` entry mirrors a reviewed plan's headline/sections
    into the transcript; its ``meta`` carries the ``kind``/``interrupt_id`` used
    to de-duplicate it.  Notices carry an optional ``kind`` for future styling.
    """

    text: str
    stamp: str
    role: str
    header: str
    kind: NotRequired[str]
    mime: NotRequired[str]
    data: NotRequired[str]
    meta: NotRequired[dict[str, Any]]
    is_error: NotRequired[bool]


class StateSection(TypedDict):
    """A status-pane section streamed by a graph node."""

    heading: str
    display: str
    summary: str
    details: dict[str, Any]
    preformatted: bool
    content_version: NotRequired[int]
    content: NotRequired[list[ContentBlock] | None]


class InspectorEntry(TypedDict):
    """An inspector entry buffered for the most recent query in a chat."""

    type: str
    node: str
    heading: str
    summary: str
    details: dict[str, Any]
    timing_seconds: NotRequired[float | None]


class InspectorMarker(TypedDict):
    """A per-query heading in the inspector pane.

    Marks the start of a query's inspection section, so entries from
    different queries can be told apart when the pane keeps them all.
    """

    type: str
    text: str
    stamp: str


class TokenUsage(TypedDict):
    """Accumulated token totals for an in-memory chat session."""

    input_tokens: int
    output_tokens: int
    total_tokens: int
    cached_tokens: int


#: Per-model accumulated totals (model name -> :class:`TokenUsage`), hydrated
#: from the context endpoint's ``usage_by_model`` projection.
TokenUsageByModel = dict[str, TokenUsage]


def format_token_usage(usage: Mapping[str, Any]) -> str:
    """Format accumulated token usage for the web/TUI status line.

    ``cached_tokens`` is a subset of ``input_tokens`` (cache reads), so it is
    shown parenthetically only when non-zero rather than added to the totals.

    :param usage: The chat's ``token_usage`` mapping.
    :returns: ``"<in> in (<cached> cached) / <out> out"``, or
        ``"<in> in / <out> out"`` when no tokens were cached.
    """
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    cached_tokens = int(usage.get("cached_tokens", 0) or 0)
    cached = f" ({cached_tokens:,} cached)" if cached_tokens else ""
    return f"{input_tokens:,} in{cached} / {output_tokens:,} out"


def format_token_usage_lines(usage: Mapping[str, Any]) -> tuple[str, str]:
    """Format accumulated token usage as separate in/out lines.

    The per-model pane rows show the input and output totals on their own
    lines, so the shared verbose line of :func:`format_token_usage` is split
    at its ``" / "`` separator.  The count formatting is therefore identical,
    including thousands separators and the cached-read note (a subset of
    ``input_tokens``, appended only when non-zero).

    :param usage: The chat's (or a model's) usage mapping.
    :returns: ``("<in> in (<cached> cached)", "<out> out")``, or
        ``("<in> in", "<out> out")`` when no tokens were cached.
    """
    input_line, _, output_line = format_token_usage(usage).partition(" / ")
    return input_line, output_line


def _abbreviate_count(count: int) -> str:
    """Abbreviate a token count for the compact usage heading.

    :param count: The raw token count.
    :returns: The plain count below 1000, else a ``k`` / ``M`` abbreviation
        with one decimal (a trailing ``.0`` is dropped).
    """
    if count < 1_000:
        return str(count)
    if count >= 1_000_000:
        text, suffix = f"{count / 1_000_000:.1f}", "M"
    else:
        text, suffix = f"{count / 1_000:.1f}", "k"
    text = text.removesuffix(".0")
    return f"{text}{suffix}"


def format_token_usage_compact(usage: Mapping[str, Any]) -> str:
    """Format accumulated token usage for the status-pane heading.

    The heading sits in a narrow status pane, so the counts are abbreviated
    and the separators carry no surrounding spaces.  The exact counts stay
    available in the expanded per-model rows, which keep the verbose format
    of :func:`format_token_usage`.

    ``cached_tokens`` is a subset of ``input_tokens`` (cache reads), so it is
    appended only when non-zero rather than added to the totals.

    :param usage: The chat's ``token_usage`` mapping.
    :returns: ``"<in> in/<out> out"``, or
        ``"<in> in/<out> out/<cached> cached"`` when tokens were cached.
    """
    input_tokens = int(usage.get("input_tokens", 0) or 0)
    output_tokens = int(usage.get("output_tokens", 0) or 0)
    cached_tokens = int(usage.get("cached_tokens", 0) or 0)
    line = (
        f"{_abbreviate_count(input_tokens)} in/{_abbreviate_count(output_tokens)} out"
    )
    if cached_tokens:
        return f"{line}/{_abbreviate_count(cached_tokens)} cached"
    return line


def format_token_usage_by_model(
    by_model: Mapping[str, Any] | None,
) -> list[tuple[str, str]]:
    """Format the per-model token usage rows for the web/TUI status pane.

    Each row is rendered with :func:`format_token_usage`, so a model's line
    reads exactly like the session total line.

    :param by_model: The chat's ``token_usage_by_model`` mapping
        (model name -> totals mapping).
    :returns: ``(model, line)`` pairs sorted by model name for a deterministic
        pane ordering, or ``[]`` when the mapping is absent or empty.
    """
    if not by_model:
        return []
    return [(model, format_token_usage(by_model[model])) for model in sorted(by_model)]


#: Label used for a usage key that carries no effort variant, so the effort
#: level is always present in a :data:`UsageTree`.
DEFAULT_EFFORT_LABEL = "(default)"

#: Per-model usage grouped for the status panes: provider -> model -> effort
#: -> accumulated totals.  The effort level is the ``#<effort>`` variant of
#: the ledger key, or :data:`DEFAULT_EFFORT_LABEL` when the key has none.
UsageTree = dict[str, dict[str, dict[str, TokenUsage]]]


def parse_usage_key(key: str) -> tuple[str, str, str]:
    """Split a usage-ledger key into its provider, model and effort parts.

    The ledger is keyed by the full model string (``provider/model#effort``),
    so the status panes group their rows by parsing that key with the shared
    :func:`parse_model_name` helper.

    :param key: The usage-ledger key (a full model string).
    :returns: ``(provider, model, effort)``.  A key with no provider prefix
        groups under ``"unknown"`` with the key itself as the model, and a
        key with no variant uses :data:`DEFAULT_EFFORT_LABEL`.
    """
    parsed = parse_model_name(key)
    provider = parsed.provider or "unknown"
    model = parsed.model_name or key
    effort = parsed.variant or DEFAULT_EFFORT_LABEL
    return provider, model, effort


def group_usage_by_model(by_model: Mapping[str, TokenUsage] | None) -> UsageTree:
    """Group per-model usage totals by provider, model and effort level.

    The status panes nest the usage rows under their provider and model, so
    the flat ledger is folded into a :data:`UsageTree`.  The ordering is
    deterministic: providers and models sort case-insensitively and then by
    exact string, and the efforts put :data:`DEFAULT_EFFORT_LABEL` first
    followed by the remaining levels alphabetically.

    :param by_model: The chat's ``token_usage_by_model`` mapping
        (model name -> totals mapping).
    :returns: The grouped usage tree, or ``{}`` when the mapping is empty.
    """
    if not by_model:
        return {}
    tree: UsageTree = {}
    for key, usage in by_model.items():
        provider, model, effort = parse_usage_key(key)
        tree.setdefault(provider, {}).setdefault(model, {})[effort] = usage
    ordered: UsageTree = {}
    for provider in sorted(tree, key=lambda item: (item.lower(), item)):
        models = tree[provider]
        ordered[provider] = {}
        for model in sorted(models, key=lambda item: (item.lower(), item)):
            efforts = models[model]
            ordered[provider][model] = {
                effort: efforts[effort]
                for effort in sorted(
                    efforts,
                    key=lambda item: (item != DEFAULT_EFFORT_LABEL, item.lower(), item),
                )
            }
    return ordered


class TurnStatus(TypedDict):
    """Per-chat turn status content (the chat-pane region under the transcript).

    Rendered under the transcript for the chat and scoped to its current
    (or last) turn.  ``kind`` selects the rendering:

    ==================  ============================================
    kind                meaning
    ==================  ============================================
    ``idle``            nothing to show
    ``progress``        an in-flight run; ``heading`` is the live line
    ``error``           a failed run; ``message`` and ``resumable`` (Retry)
    ``stopped``         the run was cancelled by the user
    ``awaiting_input``  the run paused for HITL input; the ask is on
                        :attr:`ChatData.interrupt` (ADR-0046)
    ==================  ============================================

    Any new turn (send / retry) resets it, so a terminal status never
    survives past the next user action.
    """

    kind: str
    heading: NotRequired[str]
    message: NotRequired[str]
    resumable: NotRequired[bool]


def idle_turn_status() -> TurnStatus:
    """Return the empty per-chat status."""
    return {"kind": "idle"}


class ChatData(TypedDict):
    """In-memory state for one chat session (see :func:`ensure_chat`).

    Keys are created by :func:`ensure_chat`; the ``NotRequired`` ones are
    populated lazily by the stream/hydration/context-control paths.  The
    dict is a frontend cache only, not an API contract.
    """

    #: Human-readable display name (from the stored title; empty until
    #: hydration or a rename).
    name: str
    #: ``datetime.timestamp()`` of creation.
    created: float
    #: Whether the chat session is pinned to the top of the list.
    pinned: bool
    #: Rendered transcript messages.
    messages: list[MessageData]
    #: Indices of transcript messages currently expanded in the UI.
    expanded: set[int]
    #: Inspector items for this chat, in order: a per-query
    #: :class:`InspectorMarker` followed by that query's entries.  Kept
    #: for the browser session (not persisted).
    inspector_entries: list[InspectorEntry | InspectorMarker]
    #: Indices into ``inspector_entries`` currently expanded in the UI.
    inspector_expanded: set[int]
    #: Indices of inspector query sections currently collapsed.
    inspector_sections_collapsed: set[int]
    #: Status-pane sections, keyed by node label / section key.
    state_sections: dict[str, StateSection]
    #: Current/last turn's status (progress/error/stopped/awaiting_input).
    turn_status: TurnStatus
    #: Active model config per role (from ``fetch_active_models``).
    model_info: dict[str, dict[str, Any]]
    #: Accumulated token totals for this chat.
    token_usage: TokenUsage
    #: Hydrated per-model token totals (model name -> totals), sourced from the
    #: context endpoint's ``usage_by_model`` projection.  The live ``usage``
    #: events carry no model identity, so this is a reload-only breakdown.
    token_usage_by_model: NotRequired[TokenUsageByModel]
    #: Hydrated graph session context (e.g. the agent operating mode).
    context: NotRequired[dict[str, Any]]
    #: Truncated first user query, from the server session list; used as a
    #: human-readable hint in the session picker / chat-list tooltip.
    preview: NotRequired[str]
    #: Pending HITL ask (ADR-0046) while the run is paused: the interrupt
    #: ``data`` (``kind``, ``question``/``questions``, ``interrupt_id`` and a
    #: ``hitl_response_schema`` when the node supplied one).  Cleared when the
    #: next turn starts.
    interrupt: NotRequired[dict[str, Any]]
    #: App-defined context-control preferences (mode / access level).
    mode_pref: NotRequired[str]
    access_pref: NotRequired[str]
    #: Absolute stores-JSON path selected for this chat (``/stores <path>``);
    #: ``None`` means the deployment default (``KLEA_STORES_CONFIG_FILE``).
    stores_config: NotRequired[str | None]
    #: Canonical ``<domain>/<store>`` identifiers switched off for this chat
    #: by ``/stores remove``; empty means every configured store is used.
    disabled_stores: NotRequired[list[str]]
    #: Whether the server reports an active run for this chat's thread, as
    #: returned by the chat-list endpoint (``GET /chat/{user_id}``).  Used by
    #: the frontends to mark a session running elsewhere.
    active: NotRequired[bool]
    #: Whether the server reports this chat is open in another client session,
    #: as returned by the chat-list endpoint (``GET /chat/{user_id}``).  Used by
    #: the frontends to mark/prevent deleting a session open elsewhere.
    open_elsewhere: NotRequired[bool]
    #: True while the chat's stored messages and events have not been fetched
    #: yet: a lazy startup hydration loads them only for the open chat, and
    #: the rest when first opened (:func:`klea_utils.ui.client.hydrate_chat_history`).
    #: Absent for a chat created or fully loaded in this session.
    history_pending: NotRequired[bool]


# Per-chat data store.  External modules may read/write this dict
# directly for performance; the helper functions below cover the
# common create-or-get and sorted-lookup cases.
chats: dict[str, ChatData] = {}


def ensure_chat(user_id: str, chat_id: str) -> ChatData:
    """Return the chat session dict for *user_id* / *chat_id*, creating it if missing.

    The dict schema is documented on :class:`ChatData`; this function
    creates the always-present keys and returns the (possibly new) entry.
    """
    key = f"{user_id}:{chat_id}"
    if key not in chats:
        now = datetime.now().astimezone()
        logger.debug("creating %s", key)
        chats[key] = {
            "name": "",
            "created": now.timestamp(),
            "pinned": False,
            "messages": [],
            "expanded": set(),
            "inspector_entries": [],
            "inspector_expanded": set(),
            "inspector_sections_collapsed": set(),
            "state_sections": {},
            "turn_status": idle_turn_status(),
            "model_info": {},
            "token_usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cached_tokens": 0,
            },
            "stores_config": None,
            "disabled_stores": [],
            "active": False,
        }
    else:
        logger.debug("found existing %s", key)
    return chats[key]


def interrupt_display(
    response: Mapping[str, Any] | None,
    *,
    cancel: bool = False,
    questions: list[Any] | None = None,
) -> str:
    """Render a HITL answer/cancel as the user turn shown in the transcript.

    Delegates to :func:`klea_utils.api.hitl.render_interrupt_response` (the
    same renderer the server uses for the persisted row) so the live and
    reloaded text cannot drift; a cancel is marked locally (the server writes
    no user row for a cancel).

    :param response: The resume mapping sent to the server, or ``None``.
    :param cancel: Whether the user cancelled the interrupt.
    :param questions: The pending ask's ``questions`` entries, so each answer
        can be paired with the question it answers.
    :returns: The user-turn text.
    """
    if cancel or not response:
        return "(cancelled)"
    return render_interrupt_response(response, questions)


def resolve_choice(
    pending: Any,
    pref: Any,
    context_value: Any,
    allowed: Container[str],
    default: str,
) -> str:
    """Return the effective UI choice from pending, pref, context, default.

    Used by the status-pane context controls (operating mode / tool access
    level) so their defaults render before a chat exists: the caller passes
    the pending request (``PageContext.query_extra``), the per-chat
    preference, and the hydrated context value; the first one that is a known
    option wins, otherwise *default*.

    :param pending: The pending request (next query's value), or ``None``.
    :param pref: The per-chat preference, or ``None``.
    :param context_value: The value from the hydrated ``context`` event.
    :param allowed: The set of valid option values.
    :param default: The fallback value.
    :returns: The first valid value among the candidates, else *default*.
    """
    for value in (pending, pref, context_value):
        if value in allowed:
            return value
    return default


def resolve_chat_choice(
    current_chat: Mapping[str, Any] | None,
    pending: Any,
    pref: Any,
    context_value: Any,
    allowed: Container[str],
    default: str,
) -> str:
    """Return the effective choice for *current_chat*.

    ``pending`` (``PageContext.query_extra``) is page-session scoped, not
    per-chat, so it is only consulted before a chat exists -- e.g. choosing an
    operating mode or access level for the first message.  Once a chat exists
    its per-chat preference and hydrated context win, so switching chats
    restores each chat's own value instead of the last selection made
    elsewhere.

    :param current_chat: The active chat session dict, or a falsy value.
    :param pending: The pending request, or ``None``.
    :param pref: The per-chat preference, or ``None``.
    :param context_value: The value from the hydrated ``context`` event.
    :param allowed: The set of valid option values.
    :param default: The fallback value.
    :returns: The resolved value, else *default*.
    """
    if current_chat:
        pending = None
    return resolve_choice(pending, pref, context_value, allowed, default)


def missing_credentials(model_info: dict[str, Any]) -> list[str]:
    """Return roles whose resolved model needs an API key that is not set.

    Used by the UI to flag roles that cannot run until the user stores a
    provider credential (or sets the provider's environment variable).
    Roles whose provider needs no key (e.g. local Ollama) are ignored, as
    are roles with no model resolved yet.

    :param model_info: The resolved per-role config from ``fetch_active_models``
        / ``fetch_session_models`` (each value carries a ``credential`` block).
    :returns: Role names whose credential source is ``none`` but required.
    """
    missing: list[str] = []
    for role, cfg in model_info.items():
        if not cfg.get("model"):
            continue
        credential = cfg.get("credential") or {}
        if credential.get("requires_key") and credential.get("source") == "none":
            missing.append(role)
    return missing


def get_chats_sorted(user_id: str) -> list[tuple[str, ChatData]]:
    """Return (chat_id, data) pairs for *user_id*, pinned first, then by creation desc.

    Filters by the user_id prefix so that in a multi-browser scenario
    (same NiceGUI process) each user only sees their own chats.
    """
    prefix = f"{user_id}:"
    all_keys = list(chats.keys())
    matched = [k for k in all_keys if k.startswith(prefix)]
    logger.debug(
        "user_id=%s prefix=%r chats_keys=%s matched=%s",
        user_id,
        prefix,
        all_keys,
        matched,
    )
    items = [(k.split(":", 1)[1], v) for k, v in chats.items() if k.startswith(prefix)]
    items.sort(key=lambda x: (not x[1]["pinned"], -x[1]["created"]))
    return items


def chat_preview_text(text: str | None, max_chars: int = 120) -> str:
    """Return a single-line, truncated preview for a chat list or tooltip.

    Collapses whitespace (a query may contain newlines) and appends an
    ellipsis when the text exceeds *max_chars*.

    :param text: The raw preview (a first user query), or ``None``.
    :param max_chars: Maximum display length, including the ellipsis.
    :returns: The normalized preview, or ``""`` when there is none.
    """
    collapsed = " ".join(str(text or "").split())
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[: max_chars - 3].rstrip() + "..."
