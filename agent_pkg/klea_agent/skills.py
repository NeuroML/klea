# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Skill discovery, validation and loading.

This module implements the loading contract recorded in ADR-0063.  A skill
is a directory containing a ``SKILL.md`` file with YAML frontmatter followed
by a Markdown body.  Discovery reads only the frontmatter; the body is read
lazily when a skill is activated.

Both the Planner tool call and the explicit ``/skills`` command use the same
loader in this module, so the bounds and provenance are shared.
"""

from __future__ import annotations

import difflib
import logging
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

import yaml

from klea_agent.schemas import DiscoveryItem

logger = logging.getLogger(__name__)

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


class SkillValidationError(ValueError):
    """Raised when a skill directory or its frontmatter is invalid."""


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


def _read_text(path: Path) -> str:
    """Read *path* as UTF-8 text, converting OS errors to a skill error."""

    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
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
        return skill

    matches = difflib.get_close_matches(name, active_catalog.names(), n=3)
    hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
    raise SkillValidationError(f"unknown skill {name!r}.{hint}")


def _make_discovery_item(name: str, body: str) -> DiscoveryItem:
    """Build a skill-tagged :class:`DiscoveryItem`.

    The ``origin``/``is_skill`` fields are set when the installed schema has
    them; the helper remains compatible with an older ``DiscoveryItem`` that
    only defines ``source`` and ``content``.
    """

    fields = getattr(DiscoveryItem, "model_fields", None)
    if fields is None:
        fields = getattr(DiscoveryItem, "__fields__", {})

    kwargs: dict[str, Any] = {"source": name, "content": body}
    if fields:
        if "origin" in fields:
            kwargs["origin"] = SKILL_ORIGIN
        if "is_skill" in fields:
            kwargs["is_skill"] = True

    try:
        item = DiscoveryItem(**kwargs)
    except TypeError:
        item = DiscoveryItem(source=name, content=body)

    for attribute, value in (("origin", SKILL_ORIGIN), ("is_skill", True)):
        try:
            setattr(item, attribute, value)
        except (AttributeError, TypeError, ValueError):
            logger.debug("DiscoveryItem does not accept attribute %s", attribute)

    return item


def load_skill(
    name: str,
    *,
    catalog: SkillCatalog | None = None,
    body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
    project_root: Path | str | None = None,
    search_paths: Sequence[tuple[Path, SkillScope]] | None = None,
) -> DiscoveryItem:
    """Load the body of the skill named *name*.

    The body is truncated at *body_char_limit* characters with an explicit
    omission marker.  The returned item uses the skill name as its ``source``
    and the body as its ``content``, and is tagged as skill-sourced when the
    schema provides a tag field.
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

    return _make_discovery_item(skill.name, body)


def _is_skill_item(item: Any) -> bool:
    """Return whether *item* is a skill-sourced discovery item."""

    return bool(
        getattr(item, "origin", "") == SKILL_ORIGIN or getattr(item, "is_skill", False)
    )


def remove_skill_items(discovery: Any, name: str | None = None) -> int:
    """Remove skill items from *discovery* and return the number removed.

    When *name* is given, only items whose ``source`` equals it are removed;
    otherwise every skill-sourced item is removed.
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

    return removed


def render_skill_catalog(skills: Iterable[SkillMetadata]) -> str:
    """Render the Planner skill catalog block.

    The block is omitted entirely when *skills* is empty, so an installation
    without skills pays no prompt tokens.
    """

    entries = list(skills)
    if not entries:
        return ""

    lines = [
        SKILL_CATALOG_HEADING,
        "",
        "A skill can be activated by a tool call or by `/skills load`.",
        "",
    ]
    for skill in entries:
        description = " ".join(skill.description.split())
        lines.append(f"- `{skill.name}`: {description}")

    return "\n".join(lines) + "\n"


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
    "SKILL_ORIGIN",
    "SkillCatalog",
    "SkillDiscoveryError",
    "SkillMetadata",
    "SkillScope",
    "SkillValidationError",
    "default_skill_search_paths",
    "discover_skills",
    "load_skill",
    "parse_skill_frontmatter",
    "remove_skill_items",
    "render_skill_catalog",
    "resolve_skill",
    "validate_skill",
]
