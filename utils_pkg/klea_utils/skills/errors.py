#!/usr/bin/env python3
"""
Skill validation errors (ADR-0063).

A skill directory or its frontmatter is invalid.  The only error type is
:class:`SkillValidationError`; the module imports nothing outside the standard
library.

File: utils_pkg/klea_utils/skills/errors.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

logger = logging.getLogger(__name__)


class SkillValidationError(ValueError):
    """Raised when a skill directory or its frontmatter is invalid.

    The loader reports a missing ``SKILL.md``, an unreadable skill file,
    malformed YAML frontmatter, a name, description or optional field that
    breaks the Agent Skills bounds, or an unknown skill name (the message then
    lists close matches).
    """


__all__ = ["SkillValidationError"]
