#!/usr/bin/env python3
# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""
Height budget for status-pane sections.

Both frontends render the same streamed ``state_sections``: the Textual
status panel and the NiceGUI status drawer.  A single long section (the plan,
a busy tool round) would otherwise grow without limit and swallow the pane, so
each section's body is capped to a content-derived height and scrolls inside
itself when it overflows.

This module is frontend-neutral: it counts the lines a renderer *would*
produce and turns that count into a height budget in whole lines.  It imports
neither ``textual`` nor ``nicegui``, so the two frontends cannot drift apart.

The outer pane's scroll stays authoritative: the budget only bounds one
section's body.  The pane keeps its own scroll and its tail-follow rule, and
an expanded section that overflows scrolls internally with overscroll
contained, so its scroll never chains into the pane.

File: klea_utils/ui/status_layout.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping
from typing import Any

logger = logging.getLogger(__name__)

#: Smallest budget: even an almost empty section gets a little room.
MIN_LINES = 5

#: Largest budget: a very long section still scrolls inside the pane.
MAX_LINES = 25

#: Budgets are quantised to this many lines, so streaming item growth does
#: not resize the pane on every tick.
BAND_LINES = 5

#: Aliases naming the same values as a budget, for call sites that read the
#: constants in "budget" terms rather than "raw line count" terms.
MIN_BUDGET_LINES = MIN_LINES
MAX_BUDGET_LINES = MAX_LINES


def _block_lines(block: Any) -> int:
    """Count the display lines one content block renders to.

    Mirrors the renderers' block handling (``items``, ``fields`` and the
    ``text``/unknown kind) purely in counts, so it never raises on a malformed
    block: anything unrecognised contributes at most one line.

    :param block: A content block (a mapping with a ``type``/``kind`` key).
    :returns: The number of logical lines the block renders to.
    """
    if not isinstance(block, Mapping):
        return 1 if block else 0
    kind = block.get("type") or block.get("kind") or "text"
    if kind == "items":
        count = 0
        for item in block.get("items") or ():
            if isinstance(item, Mapping):
                text = str(item.get("text") or item.get("label") or "")
            else:
                text = str(item) if item else ""
            if text:
                count += 1
        # Consecutive visible items are separated by one blank line unless the
        # block asks for the compact layout, matching both renderers.
        if count and block.get("layout", "spaced") != "compact":
            count += count - 1
        return count
    if kind == "fields":
        fields = block.get("fields") or {}
        return len(fields) if isinstance(fields, Mapping) else 0
    text = block.get("text")
    if text is None:
        text = block.get("content") or ""
    return 1 if text else 0


def estimate_section_lines(section: Mapping[str, Any] | None) -> int:
    """Estimate how many lines a status section's body renders to.

    The count mirrors the frontends' renderers: the structured ``content``
    blocks (``items`` with their spacing, ``fields`` and plain ``text``) are
    counted block by block, and the plain ``display`` (honouring
    ``preformatted``; logical lines only, since both renderers wrap) or the
    ``summary`` is used as the fallback.

    ``details`` is deliberately not counted: it renders inside its own nested
    disclosure, so the budget floor already covers it and this helper needs no
    JSON-formatting import.

    :param section: The stored section (content/display/summary/details/...).
    :returns: The estimated number of rendered lines (never negative).
    """
    if not isinstance(section, Mapping):
        return 0
    content = section.get("content")
    if content:
        blocks = content if isinstance(content, (list, tuple)) else [content]
        return sum(_block_lines(block) for block in blocks)
    display = section.get("display", "")
    if display:
        return len(str(display).splitlines())
    summary = section.get("summary", "")
    if summary:
        return len(str(summary).splitlines())
    return 0


def section_budget_lines(section: Mapping[str, Any] | None) -> int:
    """Return the height budget, in lines, for a status section's body.

    The estimate is padded by one line (so a section that just fits does not
    immediately overflow), clamped to :data:`MIN_LINES`..:data:`MAX_LINES`, and
    quantised up to the next :data:`BAND_LINES` band.  Two counts in one band
    share a budget, so a section that grows by a line or two while streaming
    keeps its height and the pane does not jitter on every tick.

    :param section: The stored section (content/display/summary/details/...).
    :returns: The clamped, banded height budget in lines.
    """
    lines = estimate_section_lines(section) + 1
    clamped = max(MIN_LINES, min(MAX_LINES, lines))
    banded = math.ceil(clamped / BAND_LINES) * BAND_LINES
    return max(MIN_LINES, min(MAX_LINES, banded))


#: Retained for backward compatibility: the wrapper no longer caps the number
#: of lines a wrapped plan goal may occupy, so this value does not bound the
#: output (a long goal occupies as many rows as it needs).
MAX_PLAN_GOAL_LINES = 3

#: Default wrap width for a plan goal: the status pane's inner width at 80
#: columns (mirrors ``PermissionPanel.STEP_HEADING_WRAP_CHARS``).
PLAN_GOAL_WRAP_CHARS = 76

#: Marker appended to a single token that is wider than the wrap width.
PLAN_GOAL_ELLIPSIS = "..."


def wrap_plan_goal(
    text: str,
    *,
    prefix: str = "",
    max_lines: int = MAX_PLAN_GOAL_LINES,
    width: int = PLAN_GOAL_WRAP_CHARS,
) -> str:
    """Return a whitespace-collapsed, bounded plan goal as wrapped lines.

    The plan heading shows the goal on its own line(s) below the completion
    metrics.  The goal is whitespace-collapsed and space-wrapped to *width*
    (the words on the prefixed first line only as far as
    ``width - len(prefix)``): every whitespace run becomes a single space, an
    optional *prefix* seeds the first line verbatim, and the wrapped goal is
    emitted across as many lines as it needs -- there is no line cap and no
    tail ellipsis on a long goal.  A single token too wide for the room left on
    its line -- a path, DOI or URL with no space to break on -- moves to a
    fresh line and, only when it is wider than *width* itself, is cut with an
    ASCII ``...`` marker, so a ``...`` only ever marks a token wider than the
    wrap width and the wrapper always terminates.  Text that fits is returned
    unchanged apart from the whitespace collapse.

    :param text: The plan goal text (possibly empty or ``None``).
    :param prefix: Text seeded verbatim at the start of the first line (for
        example a ``"Goal:"`` label), with its trailing whitespace dropped so
        the first goal word follows after exactly one separator space.  The
        words that follow it share line 1
        only as far as the reduced ``width - len(prefix)`` budget, so the whole
        line still fits *width*; lines 2..*max_lines* keep the full *width*.  A
        prefix wider than *width* is still emitted verbatim, but the reduced
        budget is held to a minimum of one character so the wrapper cannot loop
        or drop the first line.  The default (no prefix) leaves the wrapping
        unchanged.
    :param max_lines: Retained for backward compatibility only; it no longer
        caps the output, so the goal is wrapped over as many lines as it needs.
    :param width: The wrap width in characters (at least one).
    :returns: The wrapped goal lines, ``"\\n"``-separated; ``""`` when there
        is no goal text.
    """
    # The prefix seeds line 1; its trailing whitespace is dropped so the
    # first goal word follows after exactly one separator space.
    prefix = str(prefix or "").rstrip()
    collapsed = " ".join(str(text or "").split())
    if not collapsed or max_lines < 1:
        return ""
    width = max(1, width)
    keep = max(1, width - len(PLAN_GOAL_ELLIPSIS))
    lines: list[str] = []
    # The prefix seeds line 1 verbatim, so only the words that follow it have to
    # fit the remaining width.  The guard keeps a pathologically wide prefix
    # from producing a zero (or negative) budget, which would never let the
    # over-long-token split below terminate.
    head = str(prefix or "")
    current = head
    budget = max(1, width - len(head)) if head else width
    for word in collapsed.split():
        # A token wider than the line it would be placed on is cut itself, so
        # an unbreakable path/DOI/URL cannot produce one over-long line.  The
        # first line's reduced budget (the prefix consumes part of it) only
        # decides the wrap: a token that still fits on a fresh, full-width
        # line is flushed there whole instead of being cut with a spurious
        # marker, so ``...`` means the text was actually cut.
        while len(word) > budget:
            if current:
                lines.append(current)
                current = ""
                budget = width
                continue
            lines.append(word[:keep].rstrip() + PLAN_GOAL_ELLIPSIS)
            word = word[keep:]
        if not current:
            current = word
        elif len(current) + 1 + len(word) <= width:
            current = f"{current} {word}"
        else:
            lines.append(current)
            current = word
            budget = width
    if current:
        lines.append(current)
    # The goal is emitted in full: the wrapped lines are returned as-is, with
    # no line-count bound and no trailing ellipsis, so a long goal simply
    # occupies as many rows as it needs below the metrics line.  Only a single
    # token too wide for a whole line is still cut, above, so the wrapper
    # always terminates.
    return "\n".join(lines)
