#!/usr/bin/env python3
"""
Tests for the shared skill primitives (ADR-0063).

These tests exercise :mod:`klea_utils.skills` in isolation: no live LLM is
used, every search path is passed explicitly (so no test depends on ``HOME``),
and all files live under ``tmp_path`` (so no POSIX-only assumptions).

File: utils_pkg/tests/test_skills.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import dataclasses
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
import yaml
from klea_utils.skills.discovery import (
    default_skill_search_paths,
    discover_skills,
    resolve_skill,
)
from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.frontmatter import parse_skill_frontmatter, validate_skill
from klea_utils.skills.loading import load_skill
from klea_utils.skills.models import (
    DEFAULT_BODY_CHAR_LIMIT,
    DEFAULT_MAX_LOADED,
    MAX_COMPATIBILITY_LENGTH,
    MAX_DESCRIPTION_LENGTH,
    MAX_NAME_LENGTH,
    OMISSION_MARKER,
    PROJECT_SKILLS_DIR,
    SKILL_CATALOG_HEADING,
    SKILL_FILE,
    SKILL_ORIGIN,
    SkillBody,
    SkillCatalog,
    SkillMetadata,
    SkillScope,
)
from klea_utils.skills.rendering import render_skill_catalog
from klea_utils.skills.state import remove_skill_items

#: The activation note the agent passes to ``render_skill_catalog``.
CATALOG_INTRO = "A skill can be activated by a tool call or by `/skills load`."


def _valid_frontmatter(name: str, **extra: Any) -> dict[str, Any]:
    """Return a minimal valid frontmatter mapping for *name*."""

    frontmatter: dict[str, Any] = {"name": name, "description": f"{name} skill"}
    frontmatter.update(extra)
    return frontmatter


def _write_skill(
    base: Path,
    directory_name: str,
    *,
    frontmatter: dict[str, Any] | None = None,
    body: str = "Body text.\n",
    text: str | None = None,
) -> Path:
    """Create ``base/<directory_name>/SKILL.md`` and return the directory."""

    directory = base / directory_name
    directory.mkdir(parents=True, exist_ok=True)

    if text is None:
        fields = (
            frontmatter
            if frontmatter is not None
            else _valid_frontmatter(directory_name)
        )
        text = "---\n" + yaml.safe_dump(fields, sort_keys=False) + "---\n" + body

    (directory / SKILL_FILE).write_text(text, encoding="utf-8")
    return directory


# ---------------------------------------------------------------------------
# Constants used by the configuration layer
# ---------------------------------------------------------------------------


def test_module_exposes_the_adr_caps() -> None:
    """The ADR caps are the defaults the configuration layer relies on."""

    assert DEFAULT_MAX_LOADED == 3
    assert DEFAULT_BODY_CHAR_LIMIT == 20000
    assert MAX_NAME_LENGTH == 64
    assert MAX_DESCRIPTION_LENGTH == 1024
    assert MAX_COMPATIBILITY_LENGTH == 500
    assert PROJECT_SKILLS_DIR == ".agents/skills"
    assert SKILL_FILE == "SKILL.md"
    assert SKILL_ORIGIN == "skill"
    assert SKILL_CATALOG_HEADING == "## Available skills"


# ---------------------------------------------------------------------------
# Frontmatter parsing
# ---------------------------------------------------------------------------


def test_parse_skill_frontmatter_returns_mapping_and_body() -> None:
    """The closing delimiter splits the YAML mapping from the Markdown body."""

    frontmatter, body = parse_skill_frontmatter(
        "---\nname: alpha\ndescription: an alpha skill\n---\nHello\nWorld\n"
    )

    assert frontmatter == {"name": "alpha", "description": "an alpha skill"}
    assert body == "Hello\nWorld"


def test_parse_skill_frontmatter_requires_leading_delimiter() -> None:
    """A file that does not open with ``---`` is rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        parse_skill_frontmatter("name: alpha\n---\n")

    assert "must start with a YAML frontmatter block" in str(excinfo.value)


def test_parse_skill_frontmatter_requires_closing_delimiter() -> None:
    """An unterminated frontmatter block is rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        parse_skill_frontmatter("---\nname: alpha\n")

    assert "frontmatter is not terminated by '---'" in str(excinfo.value)


def test_parse_skill_frontmatter_rejects_invalid_yaml() -> None:
    """Malformed YAML in the frontmatter is reported."""

    with pytest.raises(SkillValidationError) as excinfo:
        parse_skill_frontmatter("---\nname: [alpha\n---\nbody\n")

    assert "invalid YAML frontmatter" in str(excinfo.value)


def test_parse_skill_frontmatter_rejects_non_mapping_frontmatter() -> None:
    """Frontmatter must parse to a mapping, not a scalar or a list."""

    with pytest.raises(SkillValidationError) as excinfo:
        parse_skill_frontmatter("---\n- alpha\n---\nbody\n")

    assert "must be a YAML mapping" in str(excinfo.value)


def test_parse_skill_frontmatter_treats_empty_block_as_empty_mapping() -> None:
    """An empty frontmatter block yields an empty mapping and the full body."""

    frontmatter, body = parse_skill_frontmatter("---\n---\nbody\n")

    assert frontmatter == {}
    assert body == "body"


# ---------------------------------------------------------------------------
# Metadata validation
# ---------------------------------------------------------------------------


def test_validate_skill_accepts_valid_optional_fields() -> None:
    """Every optional frontmatter field is carried onto the metadata."""

    skill = validate_skill(
        {
            "name": "alpha",
            "description": "an alpha skill",
            "license": "MIT",
            "compatibility": ">=1.0",
            "metadata": {"author": "someone"},
            "allowed-tools": "read_file write_file",
        },
        "alpha",
    )

    assert skill.name == "alpha"
    assert skill.description == "an alpha skill"
    assert skill.license == "MIT"
    assert skill.compatibility == ">=1.0"
    assert skill.metadata == {"author": "someone"}
    assert skill.allowed_tools == ["read_file", "write_file"]
    assert skill.scope is SkillScope.PROJECT
    assert skill.shadowed is False
    assert skill.path == Path("alpha") / SKILL_FILE


def test_validate_skill_accepts_boundary_lengths() -> None:
    """Names and descriptions at their exact limits are accepted."""

    name = "a" * MAX_NAME_LENGTH
    skill = validate_skill(
        {"name": name, "description": "d" * MAX_DESCRIPTION_LENGTH}, name
    )

    assert skill.name == name
    assert len(skill.description) == MAX_DESCRIPTION_LENGTH


def test_validate_skill_rejects_non_mapping_frontmatter() -> None:
    """Frontmatter handed to the validator must be a mapping."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(cast(Any, ["not", "a", "mapping"]), "alpha")

    assert "frontmatter must be a mapping" in str(excinfo.value)


def test_validate_skill_requires_name() -> None:
    """A missing ``name`` is rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"description": "a skill"}, "alpha")

    assert "frontmatter field 'name' is required and must be a string" in str(
        excinfo.value
    )


def test_validate_skill_rejects_empty_name() -> None:
    """An empty ``name`` is treated as missing."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": "", "description": "a skill"}, "alpha")

    assert "frontmatter field 'name' is required and must be a string" in str(
        excinfo.value
    )


def test_validate_skill_rejects_name_too_long() -> None:
    """Names longer than the ADR bound are rejected."""

    name = "a" * (MAX_NAME_LENGTH + 1)
    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": name, "description": "a skill"}, name)

    assert f"exceeds {MAX_NAME_LENGTH} characters" in str(excinfo.value)


@pytest.mark.parametrize("name", ["Alpha", "alpha_skill", "alpha skill", "Alpha-Skill"])
def test_validate_skill_rejects_invalid_name_characters(name: str) -> None:
    """Uppercase letters, underscores and spaces are rejected in a name."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": name, "description": "a skill"}, name)

    assert "must contain only lowercase letters, digits and single hyphens" in str(
        excinfo.value
    )


@pytest.mark.parametrize("name", ["-alpha", "alpha-", "al--pha", "alpha--beta"])
def test_validate_skill_rejects_leading_trailing_or_double_hyphen(name: str) -> None:
    """Leading, trailing and consecutive hyphens are rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": name, "description": "a skill"}, name)

    assert "must contain only lowercase letters, digits and single hyphens" in str(
        excinfo.value
    )


def test_validate_skill_requires_name_to_match_directory() -> None:
    """The name must equal its containing directory name."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": "alpha", "description": "a skill"}, "beta")

    assert "must equal its directory name 'beta'" in str(excinfo.value)


def test_validate_skill_requires_non_empty_description() -> None:
    """A whitespace-only description is rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill({"name": "alpha", "description": "   "}, "alpha")

    assert "frontmatter field 'description' is required and must be a non-empty" in str(
        excinfo.value
    )


def test_validate_skill_rejects_description_too_long() -> None:
    """Descriptions longer than the ADR bound are rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(
            {"name": "alpha", "description": "d" * (MAX_DESCRIPTION_LENGTH + 1)},
            "alpha",
        )

    assert f"skill description exceeds {MAX_DESCRIPTION_LENGTH} characters" in str(
        excinfo.value
    )


def test_validate_skill_rejects_non_string_license_and_compatibility() -> None:
    """``license`` and ``compatibility`` must be strings."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(_valid_frontmatter("alpha", license=1), "alpha")
    assert "frontmatter field 'license' must be a string" in str(excinfo.value)

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(_valid_frontmatter("alpha", compatibility=1), "alpha")
    assert "frontmatter field 'compatibility' must be a string" in str(excinfo.value)


def test_validate_skill_rejects_compatibility_too_long() -> None:
    """Compatibility longer than the ADR bound is rejected."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(
            _valid_frontmatter(
                "alpha", compatibility="c" * (MAX_COMPATIBILITY_LENGTH + 1)
            ),
            "alpha",
        )

    assert f"skill compatibility exceeds {MAX_COMPATIBILITY_LENGTH} characters" in str(
        excinfo.value
    )


def test_validate_skill_rejects_non_mapping_metadata() -> None:
    """``metadata`` must be a mapping."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(_valid_frontmatter("alpha", metadata=["a", "b"]), "alpha")

    assert "frontmatter field 'metadata' must be a mapping" in str(excinfo.value)


def test_validate_skill_rejects_non_string_metadata_entries() -> None:
    """``metadata`` must map strings to strings."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(_valid_frontmatter("alpha", metadata={"count": 3}), "alpha")

    assert "frontmatter field 'metadata' must map strings to strings" in str(
        excinfo.value
    )


def test_validate_skill_rejects_non_string_allowed_tools() -> None:
    """``allowed-tools`` must be a space-separated string, not a list."""

    with pytest.raises(SkillValidationError) as excinfo:
        validate_skill(
            _valid_frontmatter("alpha", **{"allowed-tools": ["read_file"]}), "alpha"
        )

    assert "frontmatter field 'allowed-tools' must be a space-separated string" in str(
        excinfo.value
    )


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def test_discover_skills_finds_valid_skill(tmp_path: Path) -> None:
    """A valid skill directory is discovered with its metadata."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha")

    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    assert catalog.names() == ["alpha"]
    assert catalog.errors == []
    skill = catalog.skills[0]
    assert skill.path == base / "alpha" / SKILL_FILE
    assert skill.scope is SkillScope.PROJECT
    assert skill.description == "alpha skill"


def test_discover_skills_records_invalid_skill_without_loading(tmp_path: Path) -> None:
    """An invalid skill is reported as an error and is not in the catalog."""

    base = tmp_path / "skills"
    _write_skill(base, "broken", text="name: broken\ndescription: no frontmatter\n")
    _write_skill(base, "alpha")

    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    assert catalog.names() == ["alpha"]
    assert len(catalog.errors) == 1
    assert catalog.errors[0].path == base / "broken" / SKILL_FILE
    assert "must start with a YAML frontmatter block" in catalog.errors[0].message


def test_discover_skills_records_undecodable_skill_without_aborting(
    tmp_path: Path,
) -> None:
    """A SKILL.md that is not valid UTF-8 is recorded and the scan continues."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha")
    broken = base / "broken"
    broken.mkdir(parents=True, exist_ok=True)
    (broken / SKILL_FILE).write_bytes(
        b"---\nname: broken\ndescription: bad\n---\n\xff\xfe"
    )

    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    assert catalog.names() == ["alpha"]
    assert len(catalog.errors) == 1
    assert catalog.errors[0].path == base / "broken" / SKILL_FILE
    assert "cannot read skill file" in catalog.errors[0].message


def test_discover_skills_skips_missing_search_path(tmp_path: Path) -> None:
    """A search path that does not exist is skipped silently."""

    catalog = discover_skills(search_paths=[(tmp_path / "missing", SkillScope.PROJECT)])

    assert catalog.skills == []
    assert catalog.errors == []
    assert catalog.shadowed == []


def test_discover_skills_reports_shadowed_skill(tmp_path: Path) -> None:
    """An earlier search path shadows a later skill of the same name."""

    user_dir = tmp_path / "user"
    system_dir = tmp_path / "system"
    _write_skill(user_dir, "dup", body="user body\n")
    _write_skill(system_dir, "dup", body="system body\n")

    catalog = discover_skills(
        search_paths=[(user_dir, SkillScope.USER), (system_dir, SkillScope.SYSTEM)]
    )

    assert catalog.names() == ["dup"]
    assert catalog.skills[0].scope is SkillScope.USER
    assert len(catalog.shadowed) == 1
    assert catalog.shadowed[0].scope is SkillScope.SYSTEM
    assert catalog.shadowed[0].shadowed is True


def test_discover_skills_reads_only_frontmatter(tmp_path: Path) -> None:
    """Discovery needs only the frontmatter and never exposes the body."""

    base = tmp_path / "skills"
    body = "line\n" * 5000 + "---\nnot: frontmatter\n"
    _write_skill(base, "alpha", body=body)

    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    assert catalog.names() == ["alpha"]
    skill = catalog.skills[0]
    assert skill.description == "alpha skill"
    field_names = {item.name for item in dataclasses.fields(SkillMetadata)}
    assert "body" not in field_names
    assert "content" not in field_names
    assert getattr(skill, "body", None) is None


def test_discover_skills_honours_agent_skills_path(tmp_path: Path) -> None:
    """``AGENT_SKILLS_PATH`` adds env-scoped search paths after the project."""

    project_root = tmp_path / "project"
    env_dir = tmp_path / "env-skills"
    data_home = tmp_path / "data-home"
    data_dirs = tmp_path / "data-dirs"
    _write_skill(env_dir, "alpha")

    catalog = discover_skills(
        project_root=project_root,
        environ={
            "AGENT_SKILLS_PATH": str(env_dir),
            "XDG_DATA_HOME": str(data_home),
            "XDG_DATA_DIRS": str(data_dirs),
        },
    )

    assert catalog.names() == ["alpha"]
    assert catalog.skills[0].scope is SkillScope.ENV
    assert catalog.skills[0].path == env_dir / "alpha" / SKILL_FILE


def test_discover_skills_finds_user_and_system_xdg_skills(tmp_path: Path) -> None:
    """Skills are found under the XDG user and system data directories."""

    data_home = tmp_path / "data-home"
    data_dir = tmp_path / "data-dir"
    _write_skill(data_home / "agents" / "skills", "user-skill")
    _write_skill(data_dir / "agents" / "skills", "system-skill")

    catalog = discover_skills(
        project_root=tmp_path / "project",
        environ={
            "XDG_DATA_HOME": str(data_home),
            "XDG_DATA_DIRS": str(data_dir),
        },
    )

    assert catalog.names() == ["user-skill", "system-skill"]
    user_skill = catalog.get("user-skill")
    system_skill = catalog.get("system-skill")
    assert user_skill is not None
    assert system_skill is not None
    assert user_skill.scope is SkillScope.USER
    assert system_skill.scope is SkillScope.SYSTEM


# ---------------------------------------------------------------------------
# Search path construction
# ---------------------------------------------------------------------------


def test_default_skill_search_paths_order(tmp_path: Path) -> None:
    """Search paths follow the ADR precedence order."""

    project_root = tmp_path / "project"
    env_dir = tmp_path / "env-skills"
    data_home = tmp_path / "data-home"
    data_dir_one = tmp_path / "data-dir-one"
    data_dir_two = tmp_path / "data-dir-two"

    paths = default_skill_search_paths(
        project_root,
        {
            "AGENT_SKILLS_PATH": str(env_dir),
            "XDG_DATA_HOME": str(data_home),
            "XDG_DATA_DIRS": os.pathsep.join([str(data_dir_one), str(data_dir_two)]),
        },
    )

    assert paths == [
        (project_root / PROJECT_SKILLS_DIR, SkillScope.PROJECT),
        (env_dir, SkillScope.ENV),
        (data_home / "agents" / "skills", SkillScope.USER),
        (data_dir_one / "agents" / "skills", SkillScope.SYSTEM),
        (data_dir_two / "agents" / "skills", SkillScope.SYSTEM),
    ]


def test_default_skill_search_paths_dedupes(tmp_path: Path) -> None:
    """A path appearing twice keeps only its first scope."""

    project_root = tmp_path / "project"
    shared = tmp_path / "shared"
    system_root = tmp_path / "system"

    paths = default_skill_search_paths(
        project_root,
        {
            "AGENT_SKILLS_PATH": str(shared / "agents" / "skills"),
            "XDG_DATA_HOME": str(shared),
            "XDG_DATA_DIRS": str(system_root),
        },
    )

    assert paths == [
        (project_root / PROJECT_SKILLS_DIR, SkillScope.PROJECT),
        (shared / "agents" / "skills", SkillScope.ENV),
        (system_root / "agents" / "skills", SkillScope.SYSTEM),
    ]


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _catalog_with(*names: str) -> SkillCatalog:
    """Return a catalog containing a valid skill for each of *names*."""

    return SkillCatalog(
        skills=[validate_skill(_valid_frontmatter(name), name) for name in names]
    )


def test_resolve_skill_returns_known_skill() -> None:
    """A known name resolves to its metadata."""

    skill = resolve_skill("alpha", catalog=_catalog_with("alpha", "beta"))

    assert skill.name == "alpha"


def test_resolve_skill_suggests_close_match() -> None:
    """An unknown name lists close matches."""

    with pytest.raises(SkillValidationError) as excinfo:
        resolve_skill("alph", catalog=_catalog_with("alpha"))

    message = str(excinfo.value)
    assert "unknown skill 'alph'." in message
    assert "Did you mean: alpha?" in message


def test_resolve_skill_raises_without_suggestion() -> None:
    """An unknown name with no close match reports no suggestion."""

    with pytest.raises(SkillValidationError) as excinfo:
        resolve_skill("zzzz", catalog=_catalog_with("alpha"))

    assert str(excinfo.value) == "unknown skill 'zzzz'."


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_load_skill_returns_the_bounded_body(tmp_path: Path) -> None:
    """Loading returns a schema-free body with its name and scope."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha", body="Hello\nWorld\n")
    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    loaded = load_skill("alpha", catalog=catalog)

    assert isinstance(loaded, SkillBody)
    assert loaded.name == "alpha"
    assert loaded.body == "Hello\nWorld"
    assert loaded.scope is SkillScope.PROJECT
    assert loaded.path == base / "alpha" / SKILL_FILE
    field_names = {item.name for item in dataclasses.fields(SkillBody)}
    assert "content" not in field_names
    assert "origin" not in field_names


def test_load_skill_truncates_body_with_omission_marker(tmp_path: Path) -> None:
    """A body over the character limit is truncated with an explicit marker."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha", body="A" * 50)
    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    loaded = load_skill("alpha", catalog=catalog, body_char_limit=10)

    assert loaded.body == "A" * 10 + OMISSION_MARKER
    assert loaded.body.endswith(OMISSION_MARKER)
    assert OMISSION_MARKER in loaded.body


def test_load_skill_keeps_body_at_the_character_limit(tmp_path: Path) -> None:
    """A body exactly at the limit is not marked as truncated."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha", body="B" * 10)
    catalog = discover_skills(search_paths=[(base, SkillScope.PROJECT)])

    loaded = load_skill("alpha", catalog=catalog, body_char_limit=10)

    assert loaded.body == "B" * 10
    assert OMISSION_MARKER not in loaded.body


def test_load_skill_raises_for_unknown_skill(tmp_path: Path) -> None:
    """Loading an unknown skill raises the resolver error."""

    base = tmp_path / "skills"
    _write_skill(base, "alpha")

    with pytest.raises(SkillValidationError) as excinfo:
        load_skill("missing", search_paths=[(base, SkillScope.PROJECT)])

    assert "unknown skill 'missing'." in str(excinfo.value)


# ---------------------------------------------------------------------------
# Discovery-injection helpers
# ---------------------------------------------------------------------------


def test_remove_skill_items_removes_only_skill_items() -> None:
    """Only skill-sourced items are removed, optionally by name."""

    items = [
        SimpleNamespace(source="alpha", origin=SKILL_ORIGIN),
        SimpleNamespace(source="beta", origin=SKILL_ORIGIN),
        SimpleNamespace(source="gamma", origin=""),
    ]
    discovery = SimpleNamespace(items=list(items))

    removed = remove_skill_items(discovery, "alpha")

    assert removed == 1
    assert [item.source for item in discovery.items] == ["beta", "gamma"]

    removed_all = remove_skill_items(discovery)

    assert removed_all == 1
    assert [item.source for item in discovery.items] == ["gamma"]


def test_remove_skill_items_honours_the_is_skill_flag() -> None:
    """An item tagged only with ``is_skill`` is still removed."""

    items = [
        SimpleNamespace(source="alpha", is_skill=True),
        SimpleNamespace(source="gamma"),
    ]
    discovery = SimpleNamespace(items=list(items))

    assert remove_skill_items(discovery) == 1
    assert [item.source for item in discovery.items] == ["gamma"]


def test_remove_skill_items_handles_discovery_without_items() -> None:
    """A discovery object without an items collection removes nothing."""

    assert remove_skill_items(SimpleNamespace()) == 0


# ---------------------------------------------------------------------------
# Planner catalog rendering
# ---------------------------------------------------------------------------


def test_render_skill_catalog_is_empty_without_skills() -> None:
    """No skills means no prompt block at all."""

    assert render_skill_catalog([]) == ""


def test_render_skill_catalog_lists_names_and_descriptions() -> None:
    """The catalog lists each skill on one collapsed line."""

    skills = [
        validate_skill(
            _valid_frontmatter("alpha", description="first\nskill"), "alpha"
        ),
        validate_skill(_valid_frontmatter("beta", description="second skill"), "beta"),
    ]

    rendered = render_skill_catalog(skills, intro=CATALOG_INTRO)

    assert rendered.startswith(SKILL_CATALOG_HEADING + "\n")
    assert CATALOG_INTRO in rendered
    assert "- `alpha`: first skill" in rendered
    assert "- `beta`: second skill" in rendered
    assert rendered.endswith("\n")


def test_render_skill_catalog_omits_an_empty_intro() -> None:
    """Without an intro the block is the heading and the entries only."""

    skills = [validate_skill(_valid_frontmatter("alpha"), "alpha")]

    rendered = render_skill_catalog(skills)

    assert rendered == SKILL_CATALOG_HEADING + "\n\n- `alpha`: alpha skill\n"


def test_render_skill_catalog_omits_a_whitespace_only_intro() -> None:
    """A blank intro renders exactly like no intro at all."""

    skills = [validate_skill(_valid_frontmatter("alpha"), "alpha")]

    assert render_skill_catalog(skills, intro="   ") == render_skill_catalog(skills)


def test_render_skill_catalog_honours_a_custom_heading() -> None:
    """The caller can override the block heading."""

    skills = [validate_skill(_valid_frontmatter("alpha"), "alpha")]

    rendered = render_skill_catalog(skills, heading="## Skills")

    assert rendered.startswith("## Skills\n")
    assert SKILL_CATALOG_HEADING not in rendered
