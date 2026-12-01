#!/usr/bin/env python3
"""
Skill discovery-state mutation (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  An activated body is appended to a session's
discovery with the provenance tag :data:`~klea_utils.skills.models.SKILL_ORIGIN`;
this module removes those items again when a skill is unloaded or the session's
skills are cleared.

The helpers are duck-typed: they read ``discovery.items`` and the item's
``origin``/``is_skill``/``source`` attributes with :func:`getattr`, so no schema
is imported and any Klea package can reuse them with its own discovery object.

File: utils_pkg/klea_utils/skills/state.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from typing import Any

from klea_utils.skills.models import SKILL_ORIGIN

logger = logging.getLogger(__name__)


def _is_skill_item(item: Any) -> bool:
    """Return whether *item* is a skill-sourced discovery item.

    Reads the provenance tag, falling back to the ``is_skill`` flag, so an item
    is recognised whichever of the two the installed schema provides.

    :param item: A discovery item.
    :returns: ``True`` when the item carries a skill body.
    """

    return bool(
        getattr(item, "origin", "") == SKILL_ORIGIN or getattr(item, "is_skill", False)
    )


def remove_skill_items(discovery: Any, name: str | None = None) -> int:
    """Remove skill items from *discovery* and return the number removed.

    When *name* is given, only items whose ``source`` equals it are removed;
    otherwise every skill-sourced item is removed.  The collection is copied
    before iteration, so removing items while walking it is safe.

    :param discovery: A discovery object with an ``items`` collection.
    :param name: Skill name to remove; every skill item when ``None``.
    :returns: How many items were removed.
    """

    items = getattr(discovery, "items", None)
    if items is None:
        logger.debug("discovery object has no items collection")
        return 0

    removed = 0
    for item in list(items):
        if not _is_skill_item(item):
            continue
        if name is not None and getattr(item, "source", None) != name:
            continue
        try:
            items.remove(item)
            removed += 1
        except ValueError:
            logger.debug("skill item %s already removed", item)

    logger.debug(f"removed {removed} skill item(s): {name = }")
    return removed


__all__ = [
    "remove_skill_items",
]
