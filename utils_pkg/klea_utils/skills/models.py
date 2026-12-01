#!/usr/bin/env python3
"""
Skill constants and data models (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  This module holds the bounds and constants, the
frontmatter :class:`SkillMetadata`, the discovery records, the
:class:`SkillScope` precedence enum and the loaded :class:`SkillBody`.

Nothing here imports :mod:`klea_agent` or any schema: the models are plain
dataclasses so that every Klea package can share them.

File: utils_pkg/klea_utils/skills/models.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

SKILL_FILE = "SKILL.md"
PROJECT_SKILLS_DIR = ".agents/skills"
SKILL_ORIGIN = "skill"

MAX_NAME_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 1024
MAX_COMPATIBILITY_LENGTH = 500

DEFAULT_MAX_LOADED = 3
DEFAULT_BODY_CHAR_LIMIT = 20000

OMISSION_MARKER = "\n\n[... skill body truncated ...]\n"
SKILL_CATALOG_HEADING = "## Available skills"

SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


class SkillScope(str, Enum):
    """Discovery scope of a skill, in precedence order."""

    PROJECT = "project"
    ENV = "env"
    USER = "user"
    SYSTEM = "system"


@dataclass
class SkillMetadata:
    """Metadata read from a skill's frontmatter."""

    name: str
    description: str
    path: Path
    scope: SkillScope
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    allowed_tools: list[str] = field(default_factory=list)
    shadowed: bool = False


@dataclass
class SkillDiscoveryError:
    """A skill directory that was found but rejected."""

    path: Path
    message: str


@dataclass
class SkillBody:
    """The bounded body of a loaded skill.

    Returned by :func:`klea_utils.skills.loading.load_skill`.  A body over the
    character budget is truncated and ends with
    :data:`OMISSION_MARKER`, so a caller can derive truncation from the body
    itself.  Each consumer builds its own discovery item from these fields, so
    the loader stays schema-free.
    """

    name: str
    body: str
    scope: SkillScope
    path: Path | None = None


@dataclass
class SkillCatalog:
    """Result of discovering skills across the search paths."""

    skills: list[SkillMetadata] = field(default_factory=list)
    errors: list[SkillDiscoveryError] = field(default_factory=list)
    shadowed: list[SkillMetadata] = field(default_factory=list)

    def names(self) -> list[str]:
        """Return the names of all loaded skills."""

        return [skill.name for skill in self.skills]

    def get(self, name: str) -> SkillMetadata | None:
        """Return the skill with *name*, or ``None`` when absent."""

        for skill in self.skills:
            if skill.name == name:
                return skill
        return None


__all__ = [
    "DEFAULT_BODY_CHAR_LIMIT",
    "DEFAULT_MAX_LOADED",
    "MAX_COMPATIBILITY_LENGTH",
    "MAX_DESCRIPTION_LENGTH",
    "MAX_NAME_LENGTH",
    "OMISSION_MARKER",
    "PROJECT_SKILLS_DIR",
    "SKILL_CATALOG_HEADING",
    "SKILL_FILE",
    "SKILL_NAME_RE",
    "SKILL_ORIGIN",
    "SkillBody",
    "SkillCatalog",
    "SkillDiscoveryError",
    "SkillMetadata",
    "SkillScope",
]
