#!/usr/bin/env python3
"""
Shared skill discovery, validation and loading (ADR-0063).

File: utils_pkg/klea_utils/skills/__init__.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>

The subpackage is split into focused modules.  Import a symbol from the module
that defines it rather than from this package; this file deliberately performs
no re-exports, so an importer always pays only for the module it needs:

* :mod:`klea_utils.skills.errors` -- :class:`SkillValidationError`, raised when
a skill directory or its frontmatter is invalid.
* :mod:`klea_utils.skills.models` -- the bounds and constants (name,
description and compatibility lengths, the body character budget, the
omission marker, the catalog heading), :class:`SkillMetadata`, the discovery
records, the :class:`SkillScope` precedence order and :class:`SkillBody`.
* :mod:`klea_utils.skills.frontmatter` -- :func:`parse_skill_frontmatter` and
:func:`validate_skill`.
* :mod:`klea_utils.skills.discovery` -- :func:`default_skill_search_paths`,
:func:`discover_skills` and :func:`resolve_skill`.
* :mod:`klea_utils.skills.loading` -- :func:`load_skill`.
* :mod:`klea_utils.skills.rendering` -- :func:`render_skill_catalog`.
* :mod:`klea_utils.skills.state` -- :func:`remove_skill_items`.
"""

import logging

logger = logging.getLogger(__name__)
