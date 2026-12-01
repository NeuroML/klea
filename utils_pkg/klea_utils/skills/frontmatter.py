#!/usr/bin/env python3
"""
Skill frontmatter parsing and metadata validation (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  This module splits a ``SKILL.md`` into the two
parts and validates the frontmatter against the Agent Skills bounds adopted in
ADR-0063.  It imports only the standard library, ``yaml`` and the sibling
:mod:`klea_utils.skills.errors`/:mod:`klea_utils.skills.models` modules, so any
Klea package can share one parser and one set of bounds.

File: utils_pkg/klea_utils/skills/frontmatter.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.models import (
    MAX_COMPATIBILITY_LENGTH,
    MAX_DESCRIPTION_LENGTH,
    MAX_NAME_LENGTH,
    SKILL_FILE,
    SKILL_NAME_RE,
    SkillMetadata,
    SkillScope,
)

logger = logging.getLogger(__name__)


def _read_text(path: Path) -> str:
    """Read *path* as UTF-8 text, converting OS errors to a skill error."""

    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SkillValidationError(f"cannot read skill file {path}: {exc}") from exc


def parse_skill_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Split *text* into YAML frontmatter and a Markdown body.

    The frontmatter must be delimited by lines containing only ``---``.  The
    returned mapping is the parsed YAML and the returned string is the body
    after the closing delimiter.
    """

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillValidationError("SKILL.md must start with a YAML frontmatter block")

    closing_index: int | None = None
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            closing_index = index
            break

    if closing_index is None:
        raise SkillValidationError("SKILL.md frontmatter is not terminated by '---'")

    raw_frontmatter = "\n".join(lines[1:closing_index])
    try:
        parsed = yaml.safe_load(raw_frontmatter)
    except yaml.YAMLError as exc:
        raise SkillValidationError(f"invalid YAML frontmatter: {exc}") from exc

    if parsed is None:
        parsed = {}
    if not isinstance(parsed, dict):
        raise SkillValidationError("SKILL.md frontmatter must be a YAML mapping")

    body = "\n".join(lines[closing_index + 1 :])
    logger.debug(f"parsed skill frontmatter: {len(parsed) = }, {len(body) = }")
    return parsed, body


def validate_skill(
    frontmatter: Mapping[str, Any],
    directory_name: str,
    *,
    path: Path | None = None,
    scope: SkillScope = SkillScope.PROJECT,
) -> SkillMetadata:
    """Validate *frontmatter* and return its :class:`SkillMetadata`.

    The rules are those of the Agent Skills specification as adopted in
    ADR-0063: a bounded lowercase-hyphen name equal to the directory name, a
    non-empty bounded description, and bounded optional fields.
    """

    if not isinstance(frontmatter, Mapping):
        raise SkillValidationError("frontmatter must be a mapping")

    name = frontmatter.get("name")
    if not isinstance(name, str) or not name:
        raise SkillValidationError(
            "frontmatter field 'name' is required and must be a string"
        )
    if len(name) > MAX_NAME_LENGTH:
        raise SkillValidationError(
            f"skill name {name!r} exceeds {MAX_NAME_LENGTH} characters"
        )
    if not SKILL_NAME_RE.fullmatch(name):
        raise SkillValidationError(
            f"skill name {name!r} must contain only lowercase letters, digits and single hyphens"
        )
    if name != directory_name:
        raise SkillValidationError(
            f"skill name {name!r} must equal its directory name {directory_name!r}"
        )

    description = frontmatter.get("description")
    if not isinstance(description, str) or not description.strip():
        raise SkillValidationError(
            "frontmatter field 'description' is required and must be a non-empty string"
        )
    if len(description) > MAX_DESCRIPTION_LENGTH:
        raise SkillValidationError(
            f"skill description exceeds {MAX_DESCRIPTION_LENGTH} characters"
        )

    license_value = frontmatter.get("license")
    if license_value is not None and not isinstance(license_value, str):
        raise SkillValidationError("frontmatter field 'license' must be a string")

    compatibility = frontmatter.get("compatibility")
    if compatibility is not None:
        if not isinstance(compatibility, str):
            raise SkillValidationError(
                "frontmatter field 'compatibility' must be a string"
            )
        if len(compatibility) > MAX_COMPATIBILITY_LENGTH:
            raise SkillValidationError(
                f"skill compatibility exceeds {MAX_COMPATIBILITY_LENGTH} characters"
            )

    metadata_value = frontmatter.get("metadata")
    metadata: dict[str, str] = {}
    if metadata_value is not None:
        if not isinstance(metadata_value, Mapping):
            raise SkillValidationError("frontmatter field 'metadata' must be a mapping")
        for key, value in metadata_value.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise SkillValidationError(
                    "frontmatter field 'metadata' must map strings to strings"
                )
            metadata[key] = value

    allowed_tools_value = frontmatter.get("allowed-tools")
    allowed_tools: list[str] = []
    if allowed_tools_value is not None:
        if not isinstance(allowed_tools_value, str):
            raise SkillValidationError(
                "frontmatter field 'allowed-tools' must be a space-separated string"
            )
        allowed_tools = allowed_tools_value.split()

    skill_path = path if path is not None else Path(directory_name) / SKILL_FILE
    logger.debug(f"validated skill: {name = }, {scope = }, {skill_path = }")
    return SkillMetadata(
        name=name,
        description=description,
        path=skill_path,
        scope=scope,
        license=license_value,
        compatibility=compatibility,
        metadata=metadata,
        allowed_tools=allowed_tools,
    )


__all__ = [
    "parse_skill_frontmatter",
    "validate_skill",
]
