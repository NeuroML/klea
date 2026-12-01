#!/usr/bin/env python3
"""
Skill catalog rendering (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  Discovery reads only the frontmatter, and the
Planner prompt carries only the discovered names and their descriptions, so
this module renders the catalog block from metadata alone.  An installation
without skills pays no prompt tokens: the block (heading included) is omitted
entirely when nothing is discovered.

The activation sentence is supplied by the caller as *intro*, so this module
hard-codes no command name and no tool name: the agent owns its own wording and
the shared loader stays free of consumer-specific prompts.  It imports only the
standard library and the sibling :mod:`klea_utils.skills.models` module.

File: utils_pkg/klea_utils/skills/rendering.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from klea_utils.skills.models import SKILL_CATALOG_HEADING, SkillMetadata

logger = logging.getLogger(__name__)


def render_skill_catalog(
    skills: Iterable[SkillMetadata],
    *,
    heading: str = SKILL_CATALOG_HEADING,
    intro: str = "",
) -> str:
    """Render the Planner skill catalog block.

    Each skill is listed on one line as ``- `name`: description``, with the
    description's whitespace collapsed so a multi-line description cannot break
    the list.  The block is omitted entirely when *skills* is empty, so an
    installation without skills pays no prompt tokens.

    :param skills: The discovered skills to list, in discovery order.
    :param heading: Markdown heading that opens the block.
    :param intro: Optional sentence introducing the block, for example how a
        skill is activated.  It is caller-supplied so this module names no
        command or tool; an empty or whitespace-only value renders no intro
        line at all.
    :returns: The rendered block ending with a newline, or ``""`` when there is
        nothing to list.
    """

    entries = list(skills)
    if not entries:
        logger.debug("no skills to render; omitting the skill catalog")
        return ""

    intro_text = intro.strip()
    lines = [heading]
    if intro_text:
        lines.extend(["", intro_text])
    lines.append("")
    for skill in entries:
        description = " ".join(skill.description.split())
        lines.append(f"- `{skill.name}`: {description}")

    rendered = "\n".join(lines) + "\n"
    logger.debug(
        f"rendered skill catalog: {len(entries) = }, {heading = }, "
        f"{bool(intro_text) = }, {len(rendered) = }"
    )
    return rendered


__all__ = ["render_skill_catalog"]
