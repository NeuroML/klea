#!/usr/bin/env python3
"""
Markdown export of an agent plan.

Renders the session plan (the immutable goal, the plan's lifecycle status and
progress, every step with its full detail, and the abandoned plan versions) as
a single Markdown document, so a user can keep, share or grep the plan outside
the frontends.  The Markdown export is the **authoritative** detail source; the
Mermaid diagram (``plan_mermaid``) stays deliberately concise and
cross-references this document by step number.

Every field rendered here is read from the runtime schemas in
:mod:`klea_agent.schemas` -- no plan-level reason field is invented, and a
section whose data is absent is omitted rather than emitted empty.  Note that
the abandoned plan versions are **not** on ``PlanSchema``: they live on the
graph state (``KleaAgentState.plan_history``), so the caller passes that
sequence explicitly via the ``history`` parameter (the ``plan_history``
attribute of the plan object is only a fallback for mapping/legacy input).

The rendered document is ASCII only.

File: klea_agent/plan_export.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from typing import Any

from klea_utils.ui.export import export_timestamp

from klea_agent.schemas import trim_plan_history, truncate_plan_goal

logger = logging.getLogger(__name__)


def _field(obj: Any, name: str, default: Any = "") -> Any:
    """Return *name* from a model or a mapping, or *default*.

    The renderer accepts the pydantic plan/step/revision models (attribute
    access) and plain mappings (``model_dump`` output), so it can be reused
    from the graph, the API and tests alike.

    :param obj: The model, mapping, or ``None``.
    :param name: The field name to read.
    :param default: The value returned when the field is absent.
    :returns: The field value, or *default*.
    """
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        value = obj.get(name, default)
        return default if value is None else value
    value = getattr(obj, name, default)
    return default if value is None else value


def _one_line(value: Any) -> str:
    """Return *value* as a single line with collapsed whitespace.

    Multi-line prompt-facing text (a step's ``details``, a success criterion)
    is folded onto one line so it stays inside its Markdown bullet.

    :param value: The raw value.
    :returns: The collapsed, stripped text (``""`` when empty).
    """
    return " ".join(str(value or "").split())


def _status_marker(step: Any) -> str:
    """Return the bracketed status marker for *step*.

    Uses :meth:`StepSchema.status_label` (the plain-word prompt form, e.g.
    ``[DONE]``) when available, and falls back to the raw upper-cased status
    for a mapping input.

    :param step: A step model or mapping.
    :returns: The marker, e.g. ``[DONE]`` or ``[PENDING]``.
    """
    label = getattr(step, "status_label", None)
    if callable(label):
        try:
            return str(label())
        except TypeError:
            logger.debug("status_label is not callable without arguments")
    return f"[{_one_line(_field(step, 'status', 'pending')).upper()}]"


def _goal_section(goal: Any) -> list[str]:
    """Return the ``## Goal`` section, or ``[]`` when there is no goal.

    :param goal: The :class:`GoalSchema` (or mapping), or ``None``.
    :returns: The rendered lines, each section ending in a blank line.
    """
    if goal is None:
        return []
    text = _one_line(_field(goal, "goal", ""))
    criteria = _one_line(_field(goal, "success_criteria", ""))
    if not text and not criteria:
        return []
    lines = ["## Goal", ""]
    if text:
        lines += [text, ""]
    if criteria:
        lines += [f"Success criteria: {criteria}", ""]
    logger.debug(f"goal section: {bool(text) = } {bool(criteria) = }")
    return lines


def _plan_section(plan: Any) -> list[str]:
    """Return the ``## Plan`` section: status, progress, version, revisions.

    :param plan: The runtime :class:`PlanSchema` (or mapping).
    :returns: The rendered lines, ending in a blank line.
    """
    if plan is None:
        return []
    lines = ["## Plan", ""]
    status = _one_line(_field(plan, "status", ""))
    if status:
        lines.append(f"- Status: {status}")
    heading = getattr(plan, "status_heading", None)
    progress = _one_line(heading()) if callable(heading) else ""
    if progress:
        lines.append(f"- Progress: {progress}")
    version = _field(plan, "plan_version", 0)
    if version:
        lines.append(f"- Version: {version}")
    summary = getattr(plan, "revision_summary", None)
    revisions = _one_line(summary()) if callable(summary) else ""
    if revisions:
        lines.append(f"- Revision history: {revisions}")
    lines.append("")
    logger.debug(f"plan section: {status = } {progress = } {version = }")
    return lines


#: Maximum number of characters of a claim's assertion rendered in the Markdown
#: step block.
EVIDENCE_CLAIM_MAX_CHARS = 200

#: Maximum number of characters of a verbatim supporting quote rendered in the
#: Markdown step block.
EVIDENCE_QUOTE_MAX_CHARS = 300

#: Maximum number of characters of an evidence ``reason`` or a claim ``reason``
#: rendered in the Markdown step block.
EVIDENCE_REASON_MAX_CHARS = 200

#: Maximum number of characters of a retrieval ``query`` rendered in the
#: Markdown step block.
EVIDENCE_QUERY_MAX_CHARS = 200

#: Maximum number of characters of one rendered store locator line (the
#: ``domain``, ``file_name`` and joined ``headings``) in the Markdown step
#: block.
EVIDENCE_LOCATOR_MAX_CHARS = 120

#: Maximum number of lookup attempts rendered per step; further attempts are
#: reported as a single count line instead of one row each.
EVIDENCE_MAX_ATTEMPTS = 5

#: Maximum number of claims rendered per step; further claims are reported as a
#: single count line instead of one row each.
EVIDENCE_MAX_CLAIMS = 10


def _bounded_text(value: Any, max_chars: int) -> str:
    """Return *value* as one collapsed line bounded by *max_chars*.

    Reuses :func:`klea_agent.schemas.truncate_plan_goal`, so the export shows
    the same truncation marker the Mermaid export and the status pane use.

    :param value: The raw value.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The collapsed, bounded text (``""`` when empty).
    """
    return truncate_plan_goal(_one_line(value), max_chars=max_chars)


def _headings_text(headings: Any) -> str:
    """Return the joined ``headings`` locator text, or ``(none)``.

    :param headings: The headings sequence, outermost first.
    :returns: The headings joined by `` > `` (``(none)`` when empty).
    """
    joined = " > ".join(
        text for text in (_one_line(item) for item in (headings or [])) if text
    )
    return joined or "(none)"


def _locator_text(domain: Any, file_name: Any, headings: Any, sep: str) -> str:
    """Return the bounded ``domain``/``file``/``headings`` locator text.

    :param domain: The catalogue domain.
    :param file_name: The file name inside that domain.
    :param headings: The headings locating the passage, outermost first.
    :param sep: The separator between the three locator fields.
    :returns: The bounded locator text.
    """
    text = sep.join(
        (
            f"domain={_one_line(domain) or '(none)'}",
            f"file={_one_line(file_name) or '(none)'}",
            f"headings={_headings_text(headings)}",
        )
    )
    return truncate_plan_goal(text, max_chars=EVIDENCE_LOCATOR_MAX_CHARS)


_MARKDOWN_SPECIAL_CHARS = "`*_{}[]()#+-!|~" + chr(92)
_MARKDOWN_ESCAPE_TABLE = {ord(char): chr(92) + char for char in _MARKDOWN_SPECIAL_CHARS}


def _escape_markdown(value: Any) -> str:
    """Return *value* escaped for inline Markdown interpolation.

    Ampersands and angle brackets are HTML-escaped first (so raw HTML cannot
    be injected), then Markdown structural punctuation is backslash-escaped.
    The exporter's own labels, headings and ``<details>`` markup are never
    passed through this helper.

    :param value: The raw interpolated value.
    :returns: The escaped, inline-safe text.
    """
    text = str(value or "")
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return text.translate(_MARKDOWN_ESCAPE_TABLE)


def _markdown_inline(value: Any, *, fallback: str = "(none)") -> str:
    """Return *value* as escaped inline Markdown, or *fallback* when empty."""
    text = _one_line(value)
    return _escape_markdown(text) if text else fallback


def _markdown_bounded(value: Any, max_chars: int, *, fallback: str = "(none)") -> str:
    """Return bounded, escaped inline Markdown, or *fallback* when empty."""
    text = _bounded_text(value, max_chars)
    return _escape_markdown(text) if text else fallback


def _list_markdown(values: Any) -> str:
    """Return comma-joined escaped items from *values*, or ``(none)``."""
    items = [
        _escape_markdown(_one_line(item)) for item in (values or []) if _one_line(item)
    ]
    return ", ".join(items) if items else "(none)"


def _headings_markdown(headings: Any) -> str:
    """Return escaped headings joined by `` > ``, or ``(none)``.

    :param headings: The headings sequence, outermost first.
    :returns: The joined, escaped headings (``(none)`` when empty).
    """
    joined = " > ".join(
        _escape_markdown(text)
        for text in (_one_line(item) for item in (headings or []))
        if text
    )
    return joined or "(none)"


def _attempt_lines(index: int, attempt: Any) -> list[str]:
    """Return the numbered ``Attempt`` block for one retrieval attempt.

    When the attempt carries retrieved hits, each hit's file, headings and
    bounded passage text are rendered under a ``**Hits:**`` bullet.

    :param index: The one-based attempt number.
    :param attempt: A :class:`~klea_agent.schemas.StepEvidence` (or mapping).
    :returns: The rendered lines.
    """
    query = _markdown_bounded(_field(attempt, "query", ""), EVIDENCE_QUERY_MAX_CHARS)
    domain = _markdown_inline(_field(attempt, "domain", ""))
    file_name = _markdown_inline(_field(attempt, "file_name", ""))
    headings = _headings_markdown(_field(attempt, "headings", []))
    failed = "yes" if bool(_field(attempt, "failed", False)) else "no"
    lines = [
        f"{index}. **Query:** {query}",
        f"   - **Domain:** {domain}",
        f"   - **File:** {file_name}",
        f"   - **Headings:** {headings}",
        f"   - **Failed:** {failed}",
    ]
    hits = list(_field(attempt, "hits", []) or [])
    if hits:
        lines.append("   - **Hits:**")
        for hit_index, hit in enumerate(hits, start=1):
            hit_file = _markdown_inline(_field(hit, "file_name", ""))
            hit_headings = _headings_markdown(_field(hit, "headings", []))
            hit_text = _markdown_inline(_field(hit, "text", ""))
            lines.append(f"     - **Hit {hit_index}:** {hit_file} ({hit_headings})")
            lines.append(f"       - **Text:** {hit_text}")
    return lines


def _evidence_lines(step_number: int, record: Any) -> list[str]:
    """Return the ``#### Evidence`` block for one step, or ``[]`` when absent.

    An entry is rendered whenever the state holds a record for the step, even
    with every field at its default, so a recorded exemption
    (``required=false``) stays distinguishable from an absent record.  The
    ``##### Attempts`` subsection is omitted when there are no attempt rows.

    :param step_number: The plan step number the record belongs to (logging
        only).
    :param record: A :class:`~klea_agent.schemas.StepEvidenceRecord` (or
        mapping), or ``None``.
    :returns: The rendered lines, or ``[]`` when there is no record.
    """
    if record is None:
        return []
    required = "yes" if bool(_field(record, "required", True)) else "no"
    domain = _markdown_inline(_field(record, "domain", ""))
    attempts = int(_field(record, "attempts", 0) or 0)
    reason = _markdown_bounded(_field(record, "reason", ""), EVIDENCE_REASON_MAX_CHARS)
    lines = [
        "#### Evidence",
        "",
        f"- **Required:** {required}",
        f"- **Domain:** {domain}",
        f"- **Attempts:** {attempts}",
        f"- **Reason:** {reason}",
    ]
    rows = list(_field(record, "evidence", []) or [])
    if rows:
        lines += ["", "##### Attempts", ""]
        for index, attempt in enumerate(rows[:EVIDENCE_MAX_ATTEMPTS], start=1):
            lines += _attempt_lines(index, attempt)
        hidden = len(rows) - EVIDENCE_MAX_ATTEMPTS
        if hidden > 0:
            lines += ["", f"_{hidden} more attempts not shown_"]
    logger.debug(f"evidence block: {step_number = } {len(rows) = } {len(lines) = }")
    return lines


def _claim_block(index: int, claim: Any) -> list[str]:
    """Return the block for one claim record.

    ``verdict == ""`` (not yet checked) renders as ``unchecked``.  An absent
    source renders ``(none)`` for its locator fields.  ``requirement_dispute``
    is deliberately not rendered: it is a routing flag cleared on consume, and
    the explanation stays in ``reason``.

    :param index: The one-based claim number within the step.
    :param claim: A :class:`~klea_agent.schemas.ClaimVerification` (or mapping).
    :returns: The rendered lines.
    """
    text = _markdown_bounded(
        _field(claim, "claim", ""), EVIDENCE_CLAIM_MAX_CHARS, fallback="(no claim)"
    )
    source = _field(claim, "source", None)
    domain = _markdown_inline(
        _field(source, "domain", "") if source is not None else ""
    )
    file_name = _markdown_inline(
        _field(source, "file_name", "") if source is not None else ""
    )
    headings = _headings_markdown(
        _field(source, "headings", []) if source is not None else []
    )
    verdict = _markdown_inline(_field(claim, "verdict", ""), fallback="unchecked")
    origin = _markdown_inline(_field(claim, "origin", ""))
    lines = [
        f"##### Claim {index}: {text}",
        "",
        f"- **Domain:** {domain}",
        f"- **File:** {file_name}",
        f"- **Headings:** {headings}",
        f"- **Verdict:** {verdict}",
        f"- **Origin:** {origin}",
    ]
    cited_step = int(_field(claim, "cited_step", 0) or 0)
    if cited_step:
        lines.append(f"- **Cites step:** {cited_step}")
    attribution = _markdown_inline(_field(claim, "user_attribution", ""), fallback="")
    if attribution:
        lines.append(f"- **Attribution:** {attribution}")
    reason = _markdown_bounded(_field(claim, "reason", ""), EVIDENCE_REASON_MAX_CHARS)
    quote = _markdown_bounded(_field(claim, "quote", ""), EVIDENCE_QUOTE_MAX_CHARS)
    lines += [
        "",
        f"**Reason:** {reason}",
        "",
        "**Quotes:**",
        "",
        f"> {quote}",
    ]
    return lines


def _claim_lines(step_number: int, claims: Sequence[Any] | None) -> list[str]:
    """Return the ``#### Claims`` block for one step, or ``[]`` when absent.

    :param step_number: The plan step number the claims belong to (logging
        only).
    :param claims: The :class:`~klea_agent.schemas.ClaimVerification` records
        (or mappings) for the step, or ``None``.
    :returns: The rendered lines, or ``[]`` when the claim list is empty.
    """
    rows = list(claims or [])
    if not rows:
        return []
    lines = ["#### Claims"]
    for index, claim in enumerate(rows[:EVIDENCE_MAX_CLAIMS], start=1):
        lines.append("")
        lines += _claim_block(index, claim)
    hidden = len(rows) - EVIDENCE_MAX_CLAIMS
    if hidden > 0:
        lines += ["", f"_{hidden} more claims not shown_"]
    logger.debug(f"claim block: {step_number = } {len(rows) = } {len(lines) = }")
    return lines


def _unmatched_records_section(
    step_evidence: Mapping[Any, Any] | None,
    claim_verification: Mapping[Any, Any] | None,
    current_numbers: set[Any],
) -> list[str]:
    """Return the section for records whose step is not in the current plan.

    A replan can leave a ``step_evidence`` or ``claim_verification`` entry for a
    step number the current plan no longer holds.  Such records are rendered
    rather than dropped, under their own heading (never the live
    ``### Step N: summary`` form), one sub-block per step number in ascending
    order.  A non-integer key is rendered as-is rather than mis-joined to a
    step number.

    :param step_evidence: The ``step_evidence`` mapping, or ``None``.
    :param claim_verification: The ``claim_verification`` mapping, or ``None``.
    :param current_numbers: The step numbers the current plan holds.
    :returns: The rendered lines, or ``[]`` when every record is matched.
    """
    evidence = dict(step_evidence or {})
    claims = dict(claim_verification or {})
    unmatched = {
        key for key in set(evidence) | set(claims) if key not in current_numbers
    }
    if not unmatched:
        return []

    def _order(key: Any) -> tuple[int, int, str]:
        """Return a sort key: integers first and ascending, other keys after."""
        if isinstance(key, int):
            return (0, key, "")
        return (1, 0, str(key))

    ordered = sorted(unmatched, key=_order)
    lines = ["## Evidence and claims not tied to a current step", ""]
    for key in ordered:
        key_text = _markdown_inline(str(key), fallback="(none)")
        lines += [f"### Step {key_text} (not in the current plan)", ""]
        evidence_lines = _evidence_lines(key, evidence.get(key))
        claim_lines = _claim_lines(key, claims.get(key))
        if evidence_lines:
            lines += evidence_lines
        if claim_lines:
            if evidence_lines:
                lines.append("")
            lines += claim_lines
        lines.append("")
    logger.debug(f"unmatched records section: {len(ordered) = }")
    return lines


def _step_lines(
    step: Any,
    *,
    step_evidence: Mapping[Any, Any] | None = None,
    claim_verification: Mapping[Any, Any] | None = None,
) -> list[str]:
    """Return the full block for one plan step.

    The block follows the approved per-step template: metadata bullets, an
    optional ``Needs input`` list, an optional ``<details>`` block, a
    ``#### Success criteria`` section, and -- when the caller supplies them --
    the step's ``#### Evidence`` and ``#### Claims`` blocks.

    :param step: A :class:`StepSchema` (or mapping).
    :param step_evidence: The ``step_evidence`` mapping, or ``None``.
    :param claim_verification: The ``claim_verification`` mapping, or ``None``.
    :returns: The rendered lines, ending in a blank line.
    """
    number = _field(step, "step_number", 0)
    number_text = _markdown_inline(str(number), fallback="(none)")
    summary = _markdown_inline(_field(step, "summary", ""), fallback="(no summary)")
    lines = [f"### Step {number_text}: {summary}", ""]
    kind = _markdown_inline(_field(step, "kind", ""))
    status = _markdown_inline(_field(step, "status", ""))
    depends_on = _list_markdown(_field(step, "depends_on", []))
    tools = _list_markdown(_field(step, "suggested_tools", []))
    lines += [
        f"- **Kind:** {kind}",
        f"- **Status:** {status}",
        f"- **Depends on:** {depends_on}",
        f"- **Suggested tools:** {tools}",
    ]
    questions = [
        _escape_markdown(_one_line(question))
        for question in (_field(step, "needs_input", []) or [])
        if _one_line(question)
    ]
    if questions:
        lines += ["", "- **Needs input:**"]
        lines += [f"  - {question}" for question in questions]
    details = _markdown_inline(_field(step, "details", ""), fallback="")
    if details:
        lines += [
            "",
            "<details>",
            "<summary>Details</summary>",
            "",
            details,
            "",
            "</details>",
        ]
    criteria = _markdown_inline(_field(step, "success_criteria", ""))
    lines += ["", "#### Success criteria", "", criteria]
    if step_evidence:
        evidence_lines = _evidence_lines(number, step_evidence.get(number))
        if evidence_lines:
            lines += [""] + evidence_lines
    if claim_verification:
        claim_lines = _claim_lines(number, claim_verification.get(number))
        if claim_lines:
            lines += [""] + claim_lines
    lines.append("")
    return lines


def _steps_section(
    plan: Any,
    *,
    step_evidence: Mapping[Any, Any] | None = None,
    claim_verification: Mapping[Any, Any] | None = None,
) -> list[str]:
    """Return the ``## Steps`` section for every step in the plan.

    :param plan: The runtime :class:`PlanSchema` (or mapping).
    :param step_evidence: The ``step_evidence`` mapping, or ``None``.
    :param claim_verification: The ``claim_verification`` mapping, or ``None``.
    :returns: The rendered lines, ending in a blank line.
    """
    steps = list(_field(plan, "step_list", []) or [])
    logger.debug(f"steps section: {len(steps) = }")
    if not steps:
        return ["## Steps", "", "(no steps)", ""]
    lines = ["## Steps", ""]
    for step in steps:
        lines += _step_lines(
            step,
            step_evidence=step_evidence,
            claim_verification=claim_verification,
        )
    return lines


def _history_section(history: Sequence[Any] | None) -> list[str]:
    """Return the ``## Abandoned plan versions`` section, or ``[]``.

    *history* is the bounded FIFO of superseded plan versions
    (:class:`~klea_agent.schemas.PlanRevision` entries, typically
    ``KleaAgentState.plan_history``), capped for display by
    :func:`klea_agent.schemas.trim_plan_history`.  The active plan is rendered
    by :func:`_steps_section` instead.  The sequence lives on the graph state,
    not on ``PlanSchema``, so it must be supplied by the caller.

    :param history: The superseded plan versions, or ``None``.
    :returns: The rendered lines, ending in a blank line.
    """
    if not history:
        return []
    revisions = trim_plan_history(list(history))
    logger.debug(f"history section: {len(revisions) = }")
    lines = ["## Abandoned plan versions", ""]
    for revision in revisions:
        version = _field(revision, "version", 0)
        reason = _one_line(_field(revision, "abandoned_reason", "")) or (
            "(no reason recorded)"
        )
        lines += [f"### Version {version} (abandoned)", "", f"Abandoned: {reason}", ""]
        steps = list(_field(revision, "steps", []) or [])
        if not steps:
            lines += ["Steps: (none)", ""]
            continue
        lines.append("Steps:")
        for step in steps:
            number = _field(step, "step_number", 0)
            summary = _one_line(_field(step, "summary", "")) or "(no summary)"
            lines.append(f"- {_status_marker(step)} Step {number}: {summary}")
        lines.append("")
    return lines


def plan_markdown(
    plan: Any,
    *,
    goal: Any = None,
    history: Sequence[Any] | None = None,
    step_evidence: Mapping[Any, Any] | None = None,
    claim_verification: Mapping[Any, Any] | None = None,
    title: str = "",
    exported_at: str | None = None,
) -> str:
    """Render a plan as a Markdown document.

    The document is ``# Plan`` (plus the session title when given), an optional
    export timestamp, then the goal, the plan's status/progress/version, every
    step in full, and the abandoned plan versions.  Sections whose data is
    absent are omitted; the plan itself is never given a reason field it does
    not have.

    The abandoned plan versions are **not** a ``PlanSchema`` field: they live on
    the graph state (``KleaAgentState.plan_history``).  Pass that sequence via
    *history*; when it is ``None`` the renderer falls back to a
    ``plan_history`` attribute/mapping key on *plan* (a convenience for a
    pre-flattened mapping), and otherwise omits the section entirely.

    :param plan: The runtime :class:`~klea_agent.schemas.PlanSchema` (or a
        mapping with the same fields).
    :param goal: The :class:`~klea_agent.schemas.GoalSchema` (or mapping), or
        ``None`` when the goal is not part of the export.
    :param history: The superseded plan versions to render, typically
        ``state.plan_history``; ``None`` falls back to ``plan.plan_history``
        when present.
    :param step_evidence: The ``step_evidence`` mapping keyed by plan step
        number; ``None`` or empty renders no evidence bullets.
    :param claim_verification: The ``claim_verification`` mapping keyed by plan
        step number; ``None`` or empty renders no claim bullets.
    :param title: The session title; whitespace is collapsed and an empty
        title leaves the bare ``# Plan`` heading.
    :param exported_at: The timestamp line; ``None`` (default) stamps the
        current time via
        :func:`klea_utils.ui.export.export_timestamp`, ``""`` omits the line.
    :returns: The Markdown document, ending in a newline.
    """
    logger.debug(
        f"plan_markdown: {title = } {exported_at = } "
        f"{goal is not None = } {plan is not None = } "
        f"{history is not None = } {step_evidence is not None = } "
        f"{claim_verification is not None = }"
    )
    cleaned_title = _one_line(title)
    heading = f"# Plan - {cleaned_title}" if cleaned_title else "# Plan"
    lines: list[str] = [heading, ""]

    if exported_at is None:
        exported_at = export_timestamp()
    stamp = _one_line(exported_at)
    if stamp:
        lines += [f"_Exported {stamp}_", ""]

    # ``plan_history`` is graph state, not plan state: fall back to the plan
    # object only for a pre-flattened mapping that happens to carry it.
    revisions = history if history is not None else _field(plan, "plan_history", None)

    current_numbers = {
        _field(step, "step_number", 0) for step in (_field(plan, "step_list", []) or [])
    }

    lines += _goal_section(goal)
    lines += _plan_section(plan)
    lines += _steps_section(
        plan,
        step_evidence=step_evidence,
        claim_verification=claim_verification,
    )
    lines += _history_section(revisions)
    lines += _unmatched_records_section(
        step_evidence, claim_verification, current_numbers
    )

    document = "\n".join(lines).rstrip() + "\n"
    logger.debug(f"plan_markdown: rendered {len(document) = }")
    return document


#: Maximum number of characters of a step summary rendered in a Mermaid node
#: label.  A flowchart box wraps its text, and three or more wrapped lines
#: destroy the layout, so the diagram keeps identity (the step number, the join
#: key to the Markdown export) plus a bounded summary, and leaves the full text
#: to :func:`plan_markdown`.
MERMAID_SUMMARY_MAX_CHARS = 60

#: Node shape per step kind (ADR-0051): a ``tool`` step is a rectangle, a
#: ``reasoning`` step a rounded box, a ``review`` step a hexagon.
_MERMAID_SHAPES: dict[str, tuple[str, str]] = {
    "tool": ('["', '"]'),
    "reasoning": ('("', '")'),
    "review": ('{{"', '"}}'),
}

#: ``classDef`` style per status class.  Colour is a convenience only: the
#: label's status tag carries the same information, so a monochrome render (or
#: a renderer that ignores ``classDef``) loses nothing.
_MERMAID_CLASS_DEFS: tuple[tuple[str, str], ...] = (
    ("done", "fill:#d9ead3,stroke:#38761d,color:#1e3a12"),
    ("skipped", "fill:#eeeeee,stroke:#999999,color:#444444"),
    ("failed", "fill:#f4cccc,stroke:#cc0000,color:#660000"),
    ("pending", "fill:#ffffff,stroke:#666666,color:#222222"),
    ("blocked", "fill:#fff2cc,stroke:#bf9000,color:#7f6000"),
)

#: Emission order of the ``classDef``/``class`` lines.
_MERMAID_STATUS_ORDER: tuple[str, ...] = (
    "done",
    "skipped",
    "failed",
    "pending",
    "blocked",
)


def _mermaid_text(value: Any, max_chars: int = MERMAID_SUMMARY_MAX_CHARS) -> str:
    """Return *value* as safe, bounded Mermaid label text.

    Double quotes become apostrophes (a quoted Mermaid label cannot contain
    one) and every whitespace run collapses to a single space; the result is
    then bounded by :func:`klea_agent.schemas.truncate_plan_goal`, so the same
    one-line rule applies here and in the status pane.

    :param value: The raw value.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The collapsed, bounded, quote-safe text.
    """
    text = str(value or "").replace('"', "'")
    return truncate_plan_goal(text, max_chars=max_chars)


def _mermaid_status(step: Any, failed_numbers: set[Any]) -> str:
    """Return the Mermaid status class for *step*.

    ``done``/``skipped``/``failed`` come straight from the step's status; a
    ``pending`` step whose ``depends_on`` intersects *failed_numbers* is
    ``blocked`` (it cannot run while a dependency is unresolved); any other
    pending step is ``pending``.  A styled step is never dropped from the
    diagram.

    :param step: A step model or mapping.
    :param failed_numbers: Step numbers whose status is ``failed``.
    :returns: One of the classes in :data:`_MERMAID_STATUS_ORDER`.
    """
    status = _one_line(_field(step, "status", "pending")) or "pending"
    if status in ("done", "skipped", "failed"):
        return status
    depends_on = list(_field(step, "depends_on", []) or [])
    if any(dependency in failed_numbers for dependency in depends_on):
        return "blocked"
    return "pending"


def _mermaid_tag(step: Any, status_class: str) -> str:
    """Return the label's text status tag for *step*.

    The tag duplicates the class deliberately: class colours are lost in a
    monochrome or printed render and in renderers that ignore ``classDef``, and
    a ``.mmd`` is a plain text file people read with ``cat``/``grep``.  A
    pending step that still needs a fact from the user reads
    ``pending-needs-input``.

    :param step: A step model or mapping.
    :param status_class: The step's Mermaid status class.
    :returns: The status tag, e.g. ``done`` or ``pending-needs-input``.
    """
    if status_class == "pending" and list(_field(step, "needs_input", []) or []):
        return "pending-needs-input"
    return status_class


def _mermaid_node(step: Any, status_class: str) -> str:
    """Return the ``S<n>`` node line for *step*.

    :param step: A step model or mapping.
    :param status_class: The step's Mermaid status class.
    :returns: The rendered node line, shape chosen by the step's kind.
    """
    number = _field(step, "step_number", 0)
    summary = _mermaid_text(_field(step, "summary", "")) or "(no summary)"
    kind = _one_line(_field(step, "kind", "tool")) or "tool"
    opening, closing = _MERMAID_SHAPES.get(kind, _MERMAID_SHAPES["tool"])
    label = f"{number}: {summary} ({_mermaid_tag(step, status_class)})"
    return f"    S{number}{opening}{label}{closing}"


def _mermaid_edges(step: Any) -> list[str]:
    """Return one ``S<dep> --> S<n>`` edge line per ``depends_on`` entry.

    :param step: A step model or mapping.
    :returns: The rendered edge lines (possibly empty).
    """
    number = _field(step, "step_number", 0)
    return [
        f"    S{dependency} --> S{number}"
        for dependency in (_field(step, "depends_on", []) or [])
    ]


def plan_mermaid(plan: Any, *, title: str = "", markdown_name: str = "") -> str:
    """Render a plan as a Mermaid ``flowchart TD``.

    The diagram is deliberately **concise and cross-referencing**, not
    standalone: :func:`plan_markdown` is the authoritative detail source, so a
    node carries only the step number (the join key to ``### Step N``) and a
    bounded summary.  ``details``, ``success_criteria``, ``suggested_tools``,
    the ``needs_input`` questions, the goal and the abandoned plan versions are
    rendered by the Markdown export only.

    Encoding: one node per step, kind by shape (``tool`` rectangle,
    ``reasoning`` rounded box, ``review`` hexagon) and status by CSS class
    *and* by a text tag (so a monochrome render, or a renderer that ignores
    ``classDef``, still shows the status).  Every ``depends_on`` entry becomes
    one edge; a skipped, failed or blocked step is styled, never dropped, and a
    plan with no steps renders a single ``(no plan)`` node.  Nodes are emitted
    before edges, then the ``classDef`` lines, then the ``class`` lines.

    :param plan: The runtime :class:`~klea_agent.schemas.PlanSchema` (or a
        mapping with the same fields).
    :param title: The session title, carried in a leading comment when given.
    :param markdown_name: The Markdown export's filename, named in the
        cross-reference comment when known.
    :returns: The Mermaid document, ending in a newline.
    """
    steps = list(_field(plan, "step_list", []) or [])
    status = _one_line(_field(plan, "status", "")) or "unknown"
    version = _field(plan, "plan_version", 0)
    heading = getattr(plan, "status_heading", None)
    progress = _one_line(heading()) if callable(heading) else ""
    logger.debug(
        f"plan_mermaid: {len(steps) = } {status = } {version = } {progress = } "
        f"{markdown_name = }"
    )

    target = _one_line(markdown_name)
    reference = (
        f"see {target} for details, criteria and needs_input."
        if target
        else "see the Markdown plan export for details, criteria and needs_input."
    )
    plan_line = f"%% Plan: {status} - version {version}"
    if progress:
        plan_line += f" - {progress}"
    lines = [
        plan_line,
        f"%% Step numbers match the Markdown plan export (### Step N); {reference}",
    ]
    cleaned_title = _one_line(title)
    if cleaned_title:
        lines.append(f"%% Session: {cleaned_title}")
    lines.append("flowchart TD")

    if not steps:
        lines.append('    EMPTY["(no plan)"]')
        document = "\n".join(lines).rstrip() + "\n"
        logger.debug(f"plan_mermaid: rendered empty plan, {len(document) = }")
        return document

    failed_numbers = {
        _field(step, "step_number", 0)
        for step in steps
        if _one_line(_field(step, "status", "")) == "failed"
    }
    by_class: dict[str, list[str]] = {}
    for step in steps:
        status_class = _mermaid_status(step, failed_numbers)
        by_class.setdefault(status_class, []).append(
            f"S{_field(step, 'step_number', 0)}"
        )
        lines.append(_mermaid_node(step, status_class))
    for step in steps:
        lines.extend(_mermaid_edges(step))
    for name, style in _MERMAID_CLASS_DEFS:
        lines.append(f"    classDef {name} {style}")
    for name in _MERMAID_STATUS_ORDER:
        members = by_class.get(name)
        if members:
            lines.append(f"    class {','.join(members)} {name}")

    document = "\n".join(lines).rstrip() + "\n"
    logger.debug(f"plan_mermaid: rendered {len(document) = }")
    return document
