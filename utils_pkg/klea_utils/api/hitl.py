#!/usr/bin/env python3
"""
Human-in-the-loop interrupt helpers for the chat endpoints (ADR-0046).

These read a thread's pending interrupt from its checkpoint, render the
question(s) and the user's answer for the transcript, and validate an
incoming request against the thread's paused state (a paused thread may
only be continued by an answer or a cancel).  The endpoint runners in
:mod:`klea_utils.api.chat_core` call :func:`_prepare_chat_request` before
invoking the graph.

See ``devdocs/system/api-sse-sequence.md``; ADR-0046.

File: klea_utils/api/hitl.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import json
import logging
from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

logger = logging.getLogger(__name__)


def _snapshot_interrupts(snapshot: Any) -> tuple[Any, ...]:
    """Return the interrupt objects carried by a checkpoint state snapshot."""
    tasks = getattr(snapshot, "tasks", None)
    if not isinstance(tasks, (list, tuple)):
        return ()
    interrupts: list[Any] = []
    for task in tasks:
        interrupts.extend(getattr(task, "interrupts", ()) or ())
    return tuple(interrupts)


async def _pending_interrupts(graph: Any, thread_id: str) -> tuple[Any, ...]:
    """Return the interrupt objects a paused thread is waiting on (ADR-0046).

    Reads the thread's checkpoint state and collects every pending task's
    interrupts.  Returns an empty tuple when the graph has no checkpointer,
    the thread has no checkpoint, or the state cannot be read.

    :param graph: The :class:`~klea_utils.graph.base.BaseLangGraph` instance.
    :param thread_id: The checkpoint thread identifier.
    :returns: The pending interrupt objects (empty when none).
    """
    compiled = getattr(graph, "graph", None)
    if compiled is None or getattr(graph, "checkpointer", None) is None:
        return ()
    config = {"configurable": {"thread_id": thread_id}}
    try:
        snapshot = await compiled.aget_state(config)
    except Exception:  # noqa: BLE001 - a state read must never break a request
        logger.debug("Could not read checkpoint state for thread=%s", thread_id)
        return ()
    return _snapshot_interrupts(snapshot)


def _render_questions(questions: list[Any]) -> str:
    """Render an ask's question entries with their blocked step's context.

    Each entry carries the blocked step's ``step_number`` and ``summary``
    (ADR-0046), rendered as a ``Step N: summary`` line above the question so
    the user knows which step they are answering for; a bare question
    renders on its own.

    :param questions: The ask's ``questions`` entries.
    :returns: The rendered questions, joined by blank lines.
    """
    parts: list[str] = []
    for question in questions:
        if not isinstance(question, Mapping):
            continue
        text = str(question.get("question", ""))
        step_number = question.get("step_number")
        summary = str(question.get("summary", "")).strip()
        if step_number is not None and summary:
            parts.append(f"Step {step_number}: {summary}\n{text}")
        else:
            parts.append(text)
    return "\n\n".join(part for part in parts if part)


def _render_input_sections(value: Mapping[str, Any]) -> str:
    """Render the extra context sections of an input or review ask.

    An input ask's sections are extra context, such as abandoned plan
    versions, and are rendered as one block per section.  A review ask only
    contributes its ``headline`` (a plan approval or a progress checkpoint);
    its plan/digest sections are stored as their own transcript rows (see
    :func:`review_entries`), so folding them in here would duplicate them on
    reload, while the persisted question text still carries the headline.

    :param value: The ask's payload mapping.
    :returns: The rendered headline/sections, joined by blank lines.
    """
    kind = value.get("kind")
    if kind not in ("input", "review"):
        return ""
    parts: list[str] = []
    if kind == "review":
        headline = str(value.get("headline", "")).strip()
        if headline:
            parts.append(headline)
        return "\n\n".join(parts)
    sections = value.get("sections")
    if not isinstance(sections, list):
        return "\n\n".join(parts)
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        title = str(section.get("title", "")).strip()
        body = str(section.get("body", "")).strip()
        if title and body:
            parts.append(f"{title}\n{body}")
        elif title or body:
            parts.append(title or body)
    return "\n\n".join(parts)


def review_entries(value: Any) -> list[tuple[str, str]]:
    """Return the ``(title, text)`` entries a review ask shows.

    Entry 0 is the headline/question pair (its title is empty because it is
    not a section); every ``sections`` mapping then contributes one entry in
    payload order.

    :param value: The interrupt payload.
    :returns: The review's entries, or ``[]`` when *value* is not a review ask.
    """
    if not isinstance(value, Mapping) or value.get("kind") != "review":
        return []
    entries: list[tuple[str, str]] = []
    headline = str(value.get("headline", "")).strip()
    question = str(value.get("question", "")).strip()
    if headline or question:
        entries.append(("", "\n".join(part for part in (headline, question) if part)))
    sections = value.get("sections")
    if isinstance(sections, list):
        for section in sections:
            if not isinstance(section, Mapping):
                continue
            title = str(section.get("title") or "").strip() or "Details"
            body = str(section.get("body", ""))
            if not body.strip():
                continue
            entries.append((title, body))
    logger.debug("review ask renders %d entries", len(entries))
    return entries


def _review_plan_rows(value: Any) -> list[dict[str, Any]]:
    """Return the stored transcript rows for a review ask's section entries.

    Entry 0 of :func:`review_entries` is already the assistant question row,
    so only the section entries become stored rows.

    :param value: The interrupt payload.
    :returns: One stored row per section entry.
    """
    entries = review_entries(value)
    if not entries:
        return []
    interrupt_id = value.get("interrupt_id")
    return [
        {
            "role": "notice",
            "content": body,
            "metadata": {
                "kind": "plan_review",
                "header": title,
                "interrupt_id": interrupt_id,
            },
        }
        for title, body in entries[1:]
    ]


def _interrupt_question(intr: Any) -> str:
    """Render an ``Interrupt`` payload as the question text for the transcript.

    :param intr: A ``langgraph.types.Interrupt``.
    :returns: The ask's sections (for input asks) followed by the blocked
        steps' questions, joined by blank lines.
    """
    value = getattr(intr, "value", None)
    if isinstance(value, Mapping):
        sections = _render_input_sections(value)
        questions = value.get("questions")
        if isinstance(questions, list):
            question_text = _render_questions(questions)
        else:
            question_text = str(value.get("question", "")) or json.dumps(
                dict(value), default=str
            )
        return "\n\n".join(part for part in (sections, question_text) if part)
    return str(value)


def _interrupt_event_question(event: Mapping[str, Any]) -> str:
    """Render an ``interrupt`` stream event as the question text."""
    data = event.get("data")
    if not isinstance(data, Mapping):
        return ""
    sections = _render_input_sections(data)
    questions = data.get("questions")
    if isinstance(questions, list):
        question_text = _render_questions(questions)
    else:
        question_text = str(data.get("question", ""))
    return "\n\n".join(part for part in (sections, question_text) if part)


#: Human-readable labels for the review decision literals (ADR-0046).  The
#: wire values stay ``approve`` / ``revise``; the transcript mirrors the
#: frontends' button captions (``Continue`` / ``Revise with feedback``).
_REVIEW_DECISION_LABELS = {
    "approve": "Continue",
}

#: Caption for a revision request, mirroring the "Revise with feedback" button.
_REVISE_LABEL = "Revise with feedback"

#: Human-readable labels for a path-permission decision (ADR-0007).
_PERMISSION_DECISION_LABELS = {
    "once": "Allowed once",
    "session": "Allowed for session",
    "deny": "Denied",
    "not_a_path": "Not a path",
}


def _render_answers(
    value: Mapping[str, Any],
    questions: list[Any] | None = None,
) -> str | None:
    """Render an input ``answers`` list, or ``None`` when not applicable.

    Each answer follows the question it answers on the next line, with one
    blank line between pairs (matching the agent transcript).  The question
    text comes from the pending interrupt's ``questions`` entries, since the
    resume mapping itself carries only the answers; a blank answer renders as
    ``(no answer)`` and no pairs at all renders as ``""``.
    """
    answers = value.get("answers")
    if not isinstance(answers, list):
        return None
    asked = [
        str(question.get("question", ""))
        for question in (questions or [])
        if isinstance(question, Mapping)
    ]
    pairs: list[str] = []
    for index, answer in enumerate(answers):
        question = asked[index] if index < len(asked) else ""
        if not question.strip():
            question = "(question)"
        text = str(answer)
        if not text.strip():
            text = "(no answer)"
        pairs.append(f"{question}\n{text}")
    return "\n\n".join(pairs)


def _render_decisions(value: Mapping[str, Any]) -> str | None:
    """Render path-permission ``decisions``, or ``None`` when not applicable.

    Each decision is on its own line (readability when several paths were
    approved/denied/dismissed in one ask); the path is in backticks so the
    frontends (which render the user turn as Markdown) show it as code.
    """
    decisions = value.get("decisions")
    if not isinstance(decisions, list):
        return None
    parts: list[str] = []
    for entry in decisions:
        if not isinstance(entry, Mapping):
            continue
        decision = str(entry.get("decision", ""))
        label = _PERMISSION_DECISION_LABELS.get(decision, decision or "Unknown")
        key = str(entry.get("key", ""))
        heading = f"**{label}**"
        parts.append(f"- {heading}: `{key}`" if key else heading)
    return "\n".join(parts)


def _render_review_decision(value: Mapping[str, Any]) -> str | None:
    """Render a review ``decision``/``feedback``, or ``None``."""
    decision = str(value.get("decision", ""))
    if not decision:
        return None
    if decision == "revise":
        feedback = str(value.get("feedback", ""))
        if feedback.strip():
            return f"{_REVISE_LABEL}:\n{feedback}"
        return f"{_REVISE_LABEL}:"
    return _REVIEW_DECISION_LABELS.get(decision, decision)


#: Ordered renderers for an interrupt resume mapping; the first that applies
#: (returns a string) wins.  Add a renderer here for a new interrupt kind.
#: Input ``answers`` are handled separately in :func:`render_interrupt_response`
#: so each answer can be paired with its ask's question.
_RESPONSE_RENDERERS = (
    _render_decisions,
    _render_review_decision,
)


def render_interrupt_response(
    value: Mapping[str, Any],
    questions: list[Any] | None = None,
) -> str:
    """Render an interrupt resume mapping as the user turn for the transcript.

    Each interrupt kind has a renderer (see :data:`_RESPONSE_RENDERERS`):
    input ``answers`` are paired with their ask's ``questions`` (the question
    on one line, the answer on the next); path-permission ``decisions`` are
    shown as a bold label followed by the backticked key on its own line, e.g.
    "**Allowed once**: `/tmp`", "**Allowed for session**: `/proj`",
    "**Denied**: `/proj/.env`" or "**Not a path**: `not/a/real/path`"; a
    review ``decision`` becomes "Continue" /
    "Revise with feedback: <feedback>".  An unknown shape falls back to its
    JSON form.  This is display only: the wire values are unchanged.

    :param value: The interrupt resume mapping from the request.
    :param questions: The pending ask's ``questions`` entries, so each answer
        can be paired with the question it answers.

    Shared by ``chat_core`` (the persisted user row) and the web UI (the live
    transcript) so the two cannot drift.
    """
    rendered = _render_answers(value, questions)
    if rendered is not None:
        return rendered
    for renderer in _RESPONSE_RENDERERS:
        rendered = renderer(value)
        if rendered is not None:
            return rendered
    return json.dumps(dict(value), default=str)


def _resolve_request_action(
    *,
    resume: bool,
    interrupt_response: Mapping[str, Any] | None,
    interrupt_cancel: bool,
) -> str:
    """Return the request action: ``query`` | ``resume`` | ``answer`` | ``cancel``.

    Exactly one of ``resume``, ``interrupt_response`` and ``interrupt_cancel``
    may be set.

    :raises HTTPException: 400 when more than one action is set.
    """
    chosen = [
        name
        for name, flag in (
            ("resume", resume),
            ("interrupt_response", interrupt_response is not None),
            ("interrupt_cancel", interrupt_cancel),
        )
        if flag
    ]
    if len(chosen) > 1:
        raise HTTPException(
            status_code=400,
            detail="provide only one of resume, interrupt_response, interrupt_cancel",
        )
    if interrupt_cancel:
        return "cancel"
    if interrupt_response is not None:
        return "answer"
    if resume:
        return "resume"
    return "query"


async def _prepare_chat_request(
    graph: Any,
    *,
    thread_id: str,
    query: str | None,
    resume: bool,
    interrupt_response: Mapping[str, Any] | None,
    interrupt_cancel: bool,
    interrupt_id: str | None,
) -> tuple[str, Any, str | None]:
    """Validate a chat request against the thread's checkpoint state.

    Enforces the HITL invariant: while a thread is paused at an interrupt,
    only an answer or a cancel may continue it (a plain query or a failure
    resume is rejected).  Returns the action, the graph input (a query string,
    ``None`` for a failure resume, or a :class:`~langgraph.types.Command` for an
    answer/cancel), and the user turn to persist (or ``None``).

    :raises HTTPException: 400 on a malformed request; 409 when the request
        conflicts with the thread's paused state.
    """
    # Lazy: only the interrupt path needs ``Command``.
    from langgraph.types import Command

    action = _resolve_request_action(
        resume=resume,
        interrupt_response=interrupt_response,
        interrupt_cancel=interrupt_cancel,
    )
    pending = await _pending_interrupts(graph, thread_id)

    text = (query or "").strip()
    if action == "query":
        if pending:
            raise HTTPException(
                status_code=409, detail="This chat is awaiting your answer."
            )
        if not text:
            raise HTTPException(status_code=400, detail="query is required")
        return "query", text, text

    # resume / answer / cancel carry no query.
    if text:
        raise HTTPException(
            status_code=400,
            detail="query must be empty for resume/interrupt actions",
        )

    if action == "resume":
        if pending:
            raise HTTPException(
                status_code=409, detail="This chat is awaiting your answer."
            )
        return "resume", None, None

    # answer / cancel
    if not pending:
        raise HTTPException(status_code=409, detail="Nothing to answer for this chat.")
    if interrupt_id is not None and interrupt_id not in {
        getattr(intr, "id", None) for intr in pending
    }:
        raise HTTPException(status_code=409, detail="Stale interrupt answer.")

    if action == "cancel":
        return "cancel", Command(resume={"action": "cancel"}), None
    value = {"action": "answer", **dict(interrupt_response or {})}
    asked = next(
        (intr for intr in pending if getattr(intr, "id", None) == interrupt_id),
        pending[0],
    )
    payload = getattr(asked, "value", None)
    questions = payload.get("questions") if isinstance(payload, Mapping) else None
    return "answer", Command(resume=value), render_interrupt_response(value, questions)
