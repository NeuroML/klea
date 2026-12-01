#!/usr/bin/env python3
"""
Skill body loading (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  Discovery reads only the frontmatter; this module
reads the body lazily when a skill is activated, bounds it with the configured
character budget and returns it as a schema-free :class:`SkillBody`.

The return type carries no discovery schema: each consumer builds its own
discovery item from ``name``, ``body`` and ``scope``, so this module imports
only the standard library and the sibling
:mod:`klea_utils.skills.discovery`, :mod:`klea_utils.skills.errors`,
:mod:`klea_utils.skills.frontmatter` and :mod:`klea_utils.skills.models`
modules.

File: utils_pkg/klea_utils/skills/loading.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from klea_utils.skills.discovery import resolve_skill
from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.frontmatter import parse_skill_frontmatter
from klea_utils.skills.models import (
    DEFAULT_BODY_CHAR_LIMIT,
    OMISSION_MARKER,
    SkillBody,
    SkillCatalog,
    SkillScope,
)

logger = logging.getLogger(__name__)


def _read_text(path: Path) -> str:
    """Read *path* as UTF-8 text, converting OS errors to a skill error.

    :param path: The ``SKILL.md`` to read.
    :returns: The file contents.
    :raises SkillValidationError: When the file cannot be read.
    """

    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SkillValidationError(f"cannot read skill file {path}: {exc}") from exc


def load_skill(
    name: str,
    *,
    catalog: SkillCatalog | None = None,
    body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
    project_root: Path | str | None = None,
    search_paths: Sequence[tuple[Path, SkillScope]] | None = None,
) -> SkillBody:
    """Load the body of the skill named *name*.

    The name is resolved through :func:`klea_utils.skills.discovery.resolve_skill`,
    so the name rules and the close-match message are exactly those of the
    ``/skills`` command.  The body (without frontmatter) is truncated at
    *body_char_limit* characters and ends with :data:`OMISSION_MARKER` when it
    was too long, so a caller can derive truncation from the body itself.

    :param name: Skill name, as listed by discovery.
    :param catalog: Catalog to resolve against; discovered when omitted.
    :param body_char_limit: Character budget for the returned body.
    :param project_root: Project root for discovery when *catalog* is omitted.
    :param search_paths: Explicit search paths, when the caller has them.
    :returns: The bounded body with its name and discovery scope.
    :raises SkillValidationError: When the name is unknown (the message lists
        close matches) or the skill file cannot be read.
    """

    skill = resolve_skill(
        name,
        catalog=catalog,
        project_root=project_root,
        search_paths=search_paths,
    )
    text = _read_text(skill.path)
    _frontmatter, body = parse_skill_frontmatter(text)

    if len(body) > body_char_limit:
        body = body[:body_char_limit].rstrip() + OMISSION_MARKER
        logger.warning(
            "skill %s body truncated at %d characters",
            skill.name,
            body_char_limit,
        )

    logger.debug(
        f"loaded skill {skill.name!r}: {len(body) = }, {skill.scope = }, "
        f"{skill.path = }"
    )
    return SkillBody(
        name=skill.name,
        body=body,
        scope=skill.scope,
        path=skill.path,
    )


__all__ = ["load_skill"]
