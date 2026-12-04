#!/usr/bin/env python3
"""
Framework-agnostic stream-event reducer shared by the Klea frontends.

The ``/query/stream`` SSE events are turned into frontend state by
:func:`apply_stream_event`, a pure function: it mutates the chat dict it is
given and returns an action string, touching no UI, no HTTP and no NiceGUI.
The web (NiceGUI) and terminal (Textual) clients consume the same reducer, so
the event-to-state contract lives in one place; the UI-driving coroutines
(``run_stream`` / ``stop_stream``) stay in each frontend.

See ``devdocs/system/streams.md`` and ``devdocs/system/tui.md``.

File: klea_utils/ui/stream_events.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from klea_utils.ui.state import ChatData

logger = logging.getLogger(__name__)

# Status section key for a tool round.  ``ToolsCallerNode`` sets it explicitly
# on both of its emissions (the pre-dispatch ``running`` view and the
# end-of-round ``ok``/``error`` view), so the pair overwrites one section and a
# frontend can drop just that section when a turn is interrupted mid-round.
TOOL_ROUND_SECTION_KEY = "Running tools"

#: Note shown for each tool call that was still running when the run was
#: stopped.  Stopping the run does not stop a tool on the MCP server yet, so
#: the user is told to check it themselves.
STOPPED_TOOL_NOTE = (
    "Run cancelled but this tool may still be running. Please terminate it manually."
)


def apply_stream_event(chat: ChatData, event: dict[str, Any]) -> str | None:
    """Apply one stream event's pure state mutations to the *chat* dict.

    Mutates *chat* in place (token usage, status sections, inspector
    entries, and, on completion, the final message) and returns the
    action the UI layer reacts to:

    ==============  =====================================================
    return value    meaning
    ==============  =====================================================
    ``"usage"``     token usage totals were incremented
    ``"state"``     a status-pane section was stored
    ``"inspect"``   an inspection entry was appended
    ``"context"``   session context (e.g. the operating mode) was stored
    ``"notice"``    a user-facing progress notice was appended
    ``"complete"``  the final assistant message was appended
    ``"error"``     the backend signalled an error
    ``None``        no state change (progress / info / token events)
    ==============  =====================================================

    Inspector entries are appended to ``inspector_entries`` as they
    arrive; the caller renders each one incrementally.  A per-query
    marker is prepended by the caller at stream start.

    :param chat: Chat session dict (see ``state.ensure_chat``).
    :param event: Parsed SSE event dict from ``stream_events``.
    :returns: Action string described above, or ``None``.
    """
    t = event.get("type")

    if t == "context":
        # App-defined session context (e.g. the agent's operating mode,
        # ADR-0030), carried verbatim into the chat dict so
        # the page can render it (status) without app-specific
        # knowledge of every event type.
        chat.setdefault("context", {}).update(event.get("data", {}))
        return "context"

    if t == "inspect":
        data = event.get("data", {})
        chat.setdefault("inspector_entries", []).append(
            {
                "type": t,
                "node": event.get("node", ""),
                "heading": data.get("heading", ""),
                "summary": data.get("summary", ""),
                "details": data.get("details", {}),
                "timing_seconds": data.get("timing_seconds", None),
            }
        )
        return "inspect"

    if t == "usage":
        data = event.get("data", {})
        details = data.get("details", {})
        usage = chat.setdefault(
            "token_usage",
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cached_tokens": 0,
            },
        )
        for key in (
            "input_tokens",
            "output_tokens",
            "total_tokens",
            "cached_tokens",
        ):
            usage[key] += details.get(key, 0)
        # The event also carries this invocation's per-model delta, keyed by
        # the ledger's effective model name, so the breakdown accumulates live
        # instead of only on hydration.  The field is optional: when it is
        # absent or empty the total-only behaviour is unchanged and
        # ``token_usage_by_model`` stays whatever the context endpoint's
        # ``usage_by_model`` projection hydrated (see
        # ``format_token_usage_by_model``).
        by_model = details.get("by_model") or {}
        if by_model:
            per_model = chat.setdefault("token_usage_by_model", {})
            for model, totals in by_model.items():
                entry = per_model.setdefault(
                    model,
                    {
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": 0,
                        "cached_tokens": 0,
                    },
                )
                for key in (
                    "input_tokens",
                    "output_tokens",
                    "total_tokens",
                    "cached_tokens",
                ):
                    entry[key] += int((totals or {}).get(key, 0) or 0)
        return "usage"

    if t == "state":
        data = event.get("data", {})
        node = event.get("node", "")
        # Sections are keyed by ``data["key"]`` when set, else by node label,
        # so nodes can share one section (e.g. a live plan updated by the
        # Planner and the Evaluator) instead of each owning a duplicate.
        section_key = data.get("key") or node
        heading = str(data.get("heading", ""))
        if section_key == "plan":
            # The panel renders the heading verbatim as the collapsible title,
            # so a heading stored before the goal was put on its own line is
            # normalised here on replay (``klea tui --continue``).
            heading = _normalise_plan_heading(heading)
        section = {
            "heading": heading,
            "display": data.get("display", ""),
            "summary": data.get("summary", ""),
            "details": data.get("details", {}),
            "preformatted": data.get("preformatted", False),
        }
        # Structured content (and its version) is optional: copy it verbatim
        # when the emitter provided it so replay renders the same blocks
        # instead of silently dropping them.
        for key in ("content", "content_version"):
            if key in data:
                section[key] = data[key]
        from typing import cast

        from .state import StateSection

        chat.setdefault("state_sections", {})[section_key] = cast(StateSection, section)
        return "state"

    if t == "notice":
        data = event.get("data", {})
        content = str(
            data.get("summary") or (data.get("details") or {}).get("content") or ""
        ).strip()
        if not content:
            return None
        stamp = datetime.now().astimezone().strftime("%X")
        chat.setdefault("messages", []).append(
            {
                "text": content,
                "stamp": stamp,
                "role": "notice",
                "header": event.get("node", ""),
                "kind": (data.get("details") or {}).get("kind", "progress"),
            }
        )
        return "notice"

    if t == "complete":
        message = event.get("message_for_user", "")
        stamp = datetime.now().astimezone().strftime("%X")
        chat.setdefault("messages", []).append(
            {"text": message, "stamp": stamp, "role": "agent", "header": ""}
        )
        return "complete"

    if t == "tool":
        # Chat-renderable tool output (e.g. a file edit's diff).  One message
        # per entry so each renders as its own full-width block, before the
        # final answer.  ``mime`` selects the renderer; ``display`` is the
        # text fallback.
        data = event.get("data", {})
        stamp = datetime.now().astimezone().strftime("%X")
        for entry in data.get("tools", []):
            if not entry.get("data") and not entry.get("display"):
                continue
            chat.setdefault("messages", []).append(
                {
                    "text": entry.get("display", ""),
                    "stamp": stamp,
                    "role": "tool",
                    "header": entry.get("header", entry.get("title", "")),
                    "mime": entry.get("mime", ""),
                    "data": entry.get("data", ""),
                    "meta": entry.get("meta", {}),
                    "is_error": bool(entry.get("is_error", False)),
                }
            )
        return "tool"

    if t == "interrupt":
        # The run paused for HITL input (ADR-0046): store the ask so the
        # status region can render the form; cleared when the next turn starts.
        chat["interrupt"] = event.get("data", {})
        return "interrupt"

    if t == "error":
        return "error"

    return None


def _normalise_plan_heading(heading: str) -> str:
    """Return a plan heading with the goal on its own line.

    The live emitter (:meth:`klea_agent.schemas.PlanSchema.status_heading`)
    already builds ``Plan (x/y z%)\\nGoal: ...``, but a section stored before
    that change carries the metrics and the goal on one line.  Stored ``state``
    events are replayed on load (``klea tui --continue``) and the status panel
    renders ``heading`` verbatim as the collapsible title, so the two-line
    contract is restored here: a heading whose ``Goal: `` marker has no
    preceding newline gains one, while an already two-line heading is returned
    unchanged.

    :param heading: The stored heading of the ``plan`` section.
    :returns: The heading with ``Goal: `` on its own line.
    """
    marker = "Goal: "
    index = heading.find(marker)
    if index <= 0 or heading[index - 1] == "\n":
        return heading
    return f"{heading[:index].rstrip()}\n{heading[index:]}"


def replay_chat_events(chat: ChatData, events: Iterable[dict[str, Any]]) -> None:
    """Rebuild the pane state from a chat's stored UI events (ADR-0032 update).

    Mirrors the live stream so a reloaded chat shows the same inspection /
    status panes: a ``query`` event opens a new inspector section (the same
    marker the live path inserts at run start), and every other event is
    reduced through :func:`apply_stream_event`.  The transcript is hydrated
    separately from the persisted messages.

    :param chat: The chat session dict (see ``state.ensure_chat``).
    :param events: The stored events (``GET .../events``), oldest first.
    """
    for event in events:
        if event.get("type") == "query":
            chat.setdefault("inspector_entries", []).append(
                {
                    "type": "query",
                    "text": event.get("text", ""),
                    "stamp": event.get("stamp", ""),
                }
            )
            continue
        apply_stream_event(chat, event)


def stopped_tool_entries(section: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Return ``tool`` event entries for the calls a stopped run left running.

    *section* is the tool-round status section (the ``data`` of the last
    ``state`` event keyed :data:`TOOL_ROUND_SECTION_KEY`).  While the round
    runs, its ``details["running_calls"]`` lists the dispatched calls; the
    end-of-round section has none, so a run stopped after the round finished
    gets no entries.  Each entry is an error block with the call line and
    :data:`STOPPED_TOOL_NOTE`.  The server persists them and the frontends
    show them live on Stop, so both use this one helper.

    :param section: The tool-round section, or ``None`` when there is none.
    :returns: One entry per running call, else ``[]``.
    """
    if not section:
        return []
    entries: list[dict[str, Any]] = []
    for call in (section.get("details") or {}).get("running_calls") or []:
        data = f"{call.get('call', '')}\n{STOPPED_TOOL_NOTE}"
        entries.append(
            {
                "tool": call.get("tool", ""),
                "title": call.get("title", ""),
                "header": call.get("title", ""),
                "mime": "text/x-shell",
                "data": data,
                "meta": {},
                "display": f"```shell\n{data}\n```",
                "is_error": True,
            }
        )
    return entries


def apply_stopped_tool_round(chat: ChatData) -> int:
    """Append a block for each tool call still running when a run is stopped.

    Called by the frontends when the user presses Stop, so the chat shows the
    same rows the server stores for the stopped run (see
    :func:`stopped_tool_entries`).

    :param chat: Chat session dict (see ``state.ensure_chat``).
    :returns: The number of messages appended.
    """
    section = chat.get("state_sections", {}).get(TOOL_ROUND_SECTION_KEY)
    entries = stopped_tool_entries(section)
    if entries:
        apply_stream_event(chat, {"type": "tool", "data": {"tools": entries}})
    return len(entries)
