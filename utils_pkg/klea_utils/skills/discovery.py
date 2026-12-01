#!/usr/bin/env python3
"""
Skill discovery and name resolution (ADR-0063).

A skill is a directory containing a ``SKILL.md`` file with YAML frontmatter
followed by a Markdown body.  This module builds the precedence-ordered search
paths, walks them reading frontmatter only, and resolves a skill name with
close matches.  It imports only the standard library and the sibling
:mod:`klea_utils.skills.errors`, :mod:`klea_utils.skills.frontmatter` and
:mod:`klea_utils.skills.models` modules, so any Klea package shares one loader
and one set of bounds.

File: utils_pkg/klea_utils/skills/discovery.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import difflib
import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path

from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.frontmatter import (
    _read_text,
    parse_skill_frontmatter,
    validate_skill,
)
from klea_utils.skills.models import (
    PROJECT_SKILLS_DIR,
    SKILL_FILE,
    SkillCatalog,
    SkillDiscoveryError,
    SkillMetadata,
    SkillScope,
)

logger = logging.getLogger(__name__)


def _dedupe_search_paths(
    paths: Sequence[tuple[Path, SkillScope]],
) -> list[tuple[Path, SkillScope]]:
    """Drop duplicate search paths, keeping the first scope seen."""

    seen: set[str] = set()
    unique: list[tuple[Path, SkillScope]] = []
    for path, scope in paths:
        key = os.path.normpath(str(path))
        if key in seen:
            continue
        seen.add(key)
        unique.append((path, scope))
    return unique


def default_skill_search_paths(
    project_root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[tuple[Path, SkillScope]]:
    """Return the precedence-ordered skill search paths.

    The order follows ADR-0063: project scope first, then
    ``AGENT_SKILLS_PATH``, then the XDG user data directory, and finally the
    XDG system data directories.  A caller may pass an explicit project root;
    when omitted, the server's working directory is used.
    """

    env = os.environ if environ is None else environ
    root = Path(project_root).expanduser() if project_root is not None else Path.cwd()

    paths: list[tuple[Path, SkillScope]] = [
        (root / PROJECT_SKILLS_DIR, SkillScope.PROJECT),
    ]

    agent_paths = env.get("AGENT_SKILLS_PATH", "")
    for entry in agent_paths.split(os.pathsep):
        stripped = entry.strip()
        if stripped:
            paths.append((Path(stripped).expanduser(), SkillScope.ENV))

    data_home = env.get("XDG_DATA_HOME") or "~/.local/share"
    paths.append((Path(data_home).expanduser() / "agents" / "skills", SkillScope.USER))

    data_dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for entry in data_dirs.split(os.pathsep):
        stripped = entry.strip()
        if stripped:
            paths.append(
                (Path(stripped).expanduser() / "agents" / "skills", SkillScope.SYSTEM)
            )

    return _dedupe_search_paths(paths)


def _iter_skill_files(base: Path, max_depth: int = 2) -> Iterable[Path]:
    """Yield ``SKILL.md`` files below *base* up to *max_depth*.

    Depth zero is *base* itself, depth one is a skill directory directly below
    it, and depth two is a skill directory inside a package directory.
    """

    if not base.is_dir():
        logger.debug("skill search path %s does not exist", base)
        return

    for root, dirs, files in os.walk(base):
        root_path = Path(root)
        relative = os.path.relpath(root, base)
        depth = 0 if relative == os.curdir else len(Path(relative).parts)
        if depth > max_depth:
            dirs[:] = []
            continue

        dirs[:] = sorted(
            name for name in dirs if not name.startswith(".") and name != "__pycache__"
        )

        if SKILL_FILE in files:
            yield root_path / SKILL_FILE


def discover_skills(
    search_paths: Sequence[tuple[Path, SkillScope]] | None = None,
    *,
    project_root: Path | str | None = None,
    environ: Mapping[str, str] | None = None,
) -> SkillCatalog:
    """Discover skills without reading their bodies.

    Earlier search paths win: a project skill shadows a user or system skill
    of the same name.  Invalid skills are collected as errors and are not
    included in the catalog.
    """

    paths = (
        list(search_paths)
        if search_paths is not None
        else default_skill_search_paths(project_root, environ)
    )
    catalog = SkillCatalog()
    seen: dict[str, SkillMetadata] = {}

    for base, scope in paths:
        for skill_file in sorted(_iter_skill_files(Path(base))):
            directory_name = skill_file.parent.name
            try:
                text = _read_text(skill_file)
                frontmatter, _body = parse_skill_frontmatter(text)
                metadata = validate_skill(
                    frontmatter,
                    directory_name,
                    path=skill_file,
                    scope=scope,
                )
            except SkillValidationError as exc:
                logger.warning("skipping invalid skill at %s: %s", skill_file, exc)
                catalog.errors.append(
                    SkillDiscoveryError(path=skill_file, message=str(exc))
                )
                continue

            existing = seen.get(metadata.name)
            if existing is not None:
                metadata.shadowed = True
                catalog.shadowed.append(metadata)
                logger.debug(
                    "skill %s at %s is shadowed by %s",
                    metadata.name,
                    metadata.path,
                    existing.path,
                )
                continue

            seen[metadata.name] = metadata
            catalog.skills.append(metadata)

    logger.debug(
        f"discovered skills: {catalog.names() = }, "
        f"{len(catalog.errors) = }, {len(catalog.shadowed) = }"
    )
    return catalog


def resolve_skill(
    name: str,
    catalog: SkillCatalog | None = None,
    *,
    project_root: Path | str | None = None,
    search_paths: Sequence[tuple[Path, SkillScope]] | None = None,
) -> SkillMetadata:
    """Return the skill named *name* from *catalog*.

    When the name is unknown, the error message lists close matches.
    """

    active_catalog = (
        catalog
        if catalog is not None
        else discover_skills(
            search_paths=search_paths,
            project_root=project_root,
        )
    )
    skill = active_catalog.get(name)
    if skill is not None:
        logger.debug(f"resolved skill {name!r} to {skill.path}")
        return skill

    matches = difflib.get_close_matches(name, active_catalog.names(), n=3)
    hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
    logger.debug(f"unknown skill {name!r}; {matches = }")
    raise SkillValidationError(f"unknown skill {name!r}.{hint}")


__all__ = [
    "default_skill_search_paths",
    "discover_skills",
    "resolve_skill",
]
