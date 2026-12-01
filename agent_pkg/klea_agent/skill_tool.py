#!/usr/bin/env python3
"""
Agent-local skill activation tool (ADR-0063).

The bundled tool server runs as a stdio subprocess, so an MCP tool cannot
write the agent's checkpointed state: a body loaded there would never reach
``discovery_persistent`` and the Planner would not see it.  The activation
tool therefore lives in the agent process.  It reuses the shared loader in
:mod:`klea_agent.skills`, so the name rules, the body character budget and
the provenance tag are exactly those of ``/skills load``, and its result is
appended to the session discovery by
:meth:`klea_agent.klea_agent.KleaAgent._record_skill_activation`.

File: klea_agent/skill_tool.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from typing import Any

from klea_utils.mcp.schemas import ToolInfo

from klea_agent.schemas import DiscoveryItem
from klea_agent.skills import (
    DEFAULT_BODY_CHAR_LIMIT,
    DEFAULT_MAX_LOADED,
    SKILL_ORIGIN,
    SkillCatalog,
    SkillValidationError,
    discover_skills,
    load_skill,
    resolve_skill,
)

logger = logging.getLogger(__name__)

#: Name the Planner names in ``suggested_tools`` and the picker binds.
SKILL_TOOL_NAME = "activate_skill"

#: Domain the tool is filed under.  The agent has a single ``code`` domain
#: (``KleaAgent._configure_resources``), so the tool sits beside the MCP tools
#: and is described, filtered and gated with them.
SKILL_TOOL_DOMAIN = "code"

SKILL_TOOL_DESCRIPTION = (
    "Load a skill's instructions into this session.\n"
    "\n"
    "Activate a skill by name: the skill's bounded body is appended to the "
    "session discovery, so its guidance applies to the current task.\n"
    "\n"
    "Use when:\n"
    "- The task needs the procedure a skill documents (the Planner skill "
    "catalogue lists the names and their descriptions).\n"
    "\n"
    "Do not use for:\n"
    "- Listing skills: the Planner's catalogue already lists every skill.\n"
    "- Loading a name that is not in that catalogue.\n"
    "\n"
    'Example: activate_skill(name="release-notes")'
)

SKILL_TOOL_SHORT_DESCRIPTION = (
    "Activate a skill: append its instructions to the session."
)

SKILL_TOOL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": (
                "Skill name, exactly as listed in the Planner's skill catalogue."
            ),
        },
    },
    "required": ["name"],
}

#: Catalogue entry for the agent-local tool.  Read-only and non-destructive:
#: it only reads a skill file that discovery has already validated, so it is
#: disclosed at both access levels and the pre-dispatch path gate has nothing
#: to ask about.  ``server`` is ``None`` because no MCP server owns it, so
#: ``/mcp disable`` can never hide it and the disabled-server check passes.
SKILL_TOOL_INFO = ToolInfo(
    title="Activate a skill",
    description=SKILL_TOOL_DESCRIPTION,
    short_description=SKILL_TOOL_SHORT_DESCRIPTION,
    input_schema=SKILL_TOOL_INPUT_SCHEMA,
    tags={"skill"},
    server=None,
    read_only=True,
    destructive=False,
    idempotent=True,
)


def skill_catalog(
    project_root: str | None = None,
    catalog: SkillCatalog | None = None,
) -> SkillCatalog:
    """Return *catalog*, or discover the skills for *project_root*.

    Discovery runs only when the caller supplied no catalog: the search paths
    are precedence-ordered (ADR-0063), so a caller that already discovered
    them (for example the ``/skills`` command) passes its catalog and both
    entry points resolve against the same skills.

    :param project_root: Project root for discovery; the working directory
        when empty or ``None``.
    :param catalog: An already discovered catalog, when the caller has one.
    :returns: The catalog to resolve names against.
    """
    if catalog is not None:
        return catalog
    active = discover_skills(project_root=project_root or None)
    logger.debug(f"skill tool discovered {len(active.skills)} skill(s)")
    return active


def activate_skill(
    name: str,
    *,
    catalog: SkillCatalog | None = None,
    project_root: str | None = None,
    body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
) -> DiscoveryItem:
    """Load *name* and return its body as a skill-tagged discovery item.

    :param name: Skill name, as listed in the Planner's skill catalogue.
    :param catalog: Catalog to resolve against; discovered when omitted.
    :param project_root: Project root for discovery when *catalog* is omitted.
    :param body_char_limit: Character budget for the returned body; an
        over-long body is truncated with the explicit omission marker.
    :returns: The skill body, tagged ``origin="skill"``.
    :raises SkillValidationError: When the name is unknown (the message lists
        close matches) or the skill file cannot be read.
    """
    active = skill_catalog(project_root, catalog)
    item = load_skill(name, catalog=active, body_char_limit=body_char_limit)
    logger.debug(f"activated skill {name!r} ({len(item.content)} chars)")
    return item


def loaded_skill_names(discovery: Any) -> list[str]:
    """Return the names of the skill items already in *discovery*.

    Reads the provenance tag rather than re-resolving the catalog, so the
    list matches what was actually injected into the session.

    :param discovery: A discovery object with an ``items`` collection.
    :returns: Loaded skill names, in injection order.
    """
    return [
        str(getattr(item, "source", ""))
        for item in getattr(discovery, "items", None) or []
        if getattr(item, "origin", "") == SKILL_ORIGIN
    ]


def add_skill_item(
    discovery: Any,
    name: str,
    *,
    catalog: SkillCatalog | None = None,
    project_root: str | None = None,
    max_loaded: int = DEFAULT_MAX_LOADED,
    body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
) -> DiscoveryItem:
    """Activate *name* and append it to *discovery*'s items.

    Activation is idempotent: a skill already loaded for the session is
    returned as-is instead of appended twice, so a repeated tool call does not
    duplicate its body in the prompt.  ``max_loaded`` bounds how many skill
    bodies the session carries (ADR caps).

    :param discovery: The discovery object whose ``items`` list is extended.
    :param name: Skill name to activate.
    :param catalog: Catalog to resolve against; discovered when omitted.
    :param project_root: Project root for discovery when *catalog* is omitted.
    :param max_loaded: Maximum number of concurrently loaded skill bodies.
    :param body_char_limit: Character budget for the appended body.
    :returns: The appended (or already present) skill item.
    :raises SkillValidationError: When the name is unknown, *discovery* has no
        ``items`` collection, or the session already holds *max_loaded*
        skills.
    """
    items = getattr(discovery, "items", None)
    if items is None:
        raise SkillValidationError("discovery object has no items collection")

    active = skill_catalog(project_root, catalog)
    # Resolve before the duplicate and cap checks, so an unknown name always
    # raises with its close matches instead of a cap message.
    skill = resolve_skill(name, catalog=active)

    for existing in items:
        if (
            getattr(existing, "origin", "") == SKILL_ORIGIN
            and getattr(existing, "source", "") == skill.name
        ):
            logger.debug(f"skill {skill.name!r} is already loaded")
            return existing

    loaded = loaded_skill_names(discovery)
    if len(loaded) >= max_loaded:
        raise SkillValidationError(
            f"cannot load {skill.name!r}: the session already has "
            f"{len(loaded)} of at most {max_loaded} skills loaded; unload one "
            "first"
        )

    item = load_skill(skill.name, catalog=active, body_char_limit=body_char_limit)
    items.append(item)
    logger.debug(
        f"appended skill {skill.name!r} to the session discovery "
        f"({len(loaded) + 1}/{max_loaded} loaded)"
    )
    return item


def register_agent_tools(tools_info: dict[str, dict[str, ToolInfo]]) -> None:
    """Add the agent-local skill tool to the per-domain tool catalogue.

    Called once the MCP catalogue is built, so the tool is described to the
    Planner, may be bound by the picker and passes the access-level and
    disabled-server filters exactly like an MCP tool.

    :param tools_info: The graph's ``{domain: {name: ToolInfo}}`` map; mutated
        in place.
    """
    domain = tools_info.setdefault(SKILL_TOOL_DOMAIN, {})
    domain[SKILL_TOOL_NAME] = SKILL_TOOL_INFO
    logger.debug(
        f"registered agent tool {SKILL_TOOL_NAME!r} in domain {SKILL_TOOL_DOMAIN!r}"
    )


__all__ = [
    "SKILL_TOOL_DESCRIPTION",
    "SKILL_TOOL_DOMAIN",
    "SKILL_TOOL_INFO",
    "SKILL_TOOL_INPUT_SCHEMA",
    "SKILL_TOOL_NAME",
    "SKILL_TOOL_SHORT_DESCRIPTION",
    "activate_skill",
    "add_skill_item",
    "loaded_skill_names",
    "register_agent_tools",
    "skill_catalog",
]
