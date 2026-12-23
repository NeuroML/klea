#!/usr/bin/env python3
"""
Agent session-command catalogue and graph handlers (ADR-0047).

Builds the agent's **server-side** command catalogue (served to frontends via
``GET /commands``) and the graph handlers the command node dispatches to.
Client-side commands (``/model``, ``/help``, ...) belong to the frontends, not
here: the backend cannot know them without a circular dependency, so a
client-side command reaching the graph is simply unknown.  ``/mode``,
``/access``, ``/mcp`` (list configured servers/tools, enable or disable a
server for the chat), ``/cwd``/``/paths`` (session root and path approvals)
and ``/skills`` (list, load, unload or clear the session's skills) are
implemented graph commands; ``/compact`` (memory-gated) hands off to the compaction
node, and ``/init`` hands off back into the normal path with a synthesised
query.  The rest are documented stubs that reply "not implemented yet"
until each lands.  See ``devdocs/system/session-commands.md``.

File: klea_agent/commands.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from klea_utils.commands.common import (
    Command,
    CommandRegistry,
    ParsedCommand,
    Subcommand,
)
from klea_utils.commands.graph import GraphCommandHandler, GraphCommandResult
from klea_utils.commands.state_edit import StateField, edit_state_fields
from klea_utils.commands.toggles import TOGGLE_COMMANDS, TOGGLE_HANDLERS
from klea_utils.mcp.access import DEFAULT_ACCESS_LEVEL
from klea_utils.mcp.path_approval import (
    find_covering_dir,
    find_matching_entry,
    format_allowed_paths,
    normalise_allowed_dirs,
    normalise_allowed_files,
    normalise_directory,
    resolve_project_root,
    resolve_user_path,
)
from klea_utils.paths import is_absolute_path
from klea_utils.skills.discovery import discover_skills, resolve_skill
from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.loading import load_skill
from klea_utils.skills.models import (
    DEFAULT_BODY_CHAR_LIMIT,
    DEFAULT_MAX_LOADED,
    OMISSION_MARKER,
    SKILL_ORIGIN,
    SkillBody,
)
from klea_utils.skills.state import remove_skill_items
from klea_utils.ui.export import export_filename
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

from klea_agent.discovery import refresh_project_files
from klea_agent.nodes.mode_router import (
    MODE_DOWNGRADE_NOTE,
    MODE_UPGRADE_REFUSED,
    MODE_UPGRADE_REFUSED_MESSAGE,
    decide_mode,
    mode_upgrade_refused,
)
from klea_agent.plan_export import plan_markdown, plan_mermaid
from klea_agent.schemas import Discovery, DiscoveryItem, Mode, truncate_plan_goal

logger = logging.getLogger(__name__)

#: The implemented server-side commands.  Further commands land here as they
#: are built; client-side commands belong to the frontends, not this module.
_MODE_COMMAND = Command(
    name="mode",
    summary="Show or set the operating mode",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    arg_hint="[general|scientific]",
)

_ACCESS_COMMAND = Command(
    name="access",
    summary="Show or set the tool access level",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    arg_hint="[read_only|full]",
)

#: ``/cwd``: show or set the session project root (the file tools' boundary
#: and default directory).  A session-state command like ``/mode``/``/access``.
_CWD_COMMAND = Command(
    name="cwd",
    summary="Show or set the session project root",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    arg_hint="[path]",
)

#: ``/paths``: show or manage the session-scoped path approvals.  A bare
#: invocation opens the generic state editor; the verbs are for quick/CLI use.
_PATHS_COMMAND = Command(
    name="paths",
    summary="Show or manage session-permitted paths",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    subcommands=(
        Subcommand(
            name="list",
            summary="List the project root and session-permitted paths",
        ),
        Subcommand(
            name="add",
            summary="Permit an existing directory for this session",
            arg_hint="<dir>",
        ),
        Subcommand(
            name="remove",
            summary="Revoke a directory or sensitive-file approval",
            arg_hint="<path>",
        ),
    ),
)

#: ``/mcp``: list the MCP servers configured for this backend and the tools
#: each exposed at setup, and switch a whole server off or on for this chat
#: (issue 226).  A bare ``/mcp`` lists; ``list`` is the explicit verb.  Runtime
#: add/remove of servers comes later.
_MCP_COMMAND = Command(
    name="mcp",
    summary="List MCP servers and enable or disable them for this chat",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    subcommands=(
        Subcommand(
            name="list",
            summary="List configured MCP servers and their tools",
        ),
        Subcommand(
            name="enable",
            summary="Use a disabled MCP server's tools again in this chat",
            arg_hint="<server>",
        ),
        Subcommand(
            name="disable",
            summary="Stop using an MCP server's tools in this chat",
            arg_hint="<server>",
        ),
    ),
)

#: ``/skills``: list, load, unload or clear the skills injected into the
#: session (ADR-0063).  A bare ``/skills`` and ``list`` report the loaded
#: skills; ``load``/``unload`` act on one name and ``clear`` drops them all.
#: The loaded bodies live in ``discovery_persistent`` with ``origin=skill``,
#: and use the same loader the Planner's skill tool call uses.
_SKILLS_COMMAND = Command(
    name="skills",
    summary="List, load or unload the skills available to this session",
    side="server",
    klass="session-state",
    persists="checkpoint",
    while_streaming="block",
    subcommands=(
        Subcommand(
            name="list",
            summary="List the skills loaded in this session",
        ),
        Subcommand(
            name="load",
            summary="Load a skill body into this session",
            arg_hint="<name>",
        ),
        Subcommand(
            name="unload",
            summary="Remove a loaded skill from this session",
            arg_hint="<name>",
        ),
        Subcommand(
            name="clear",
            summary="Remove every loaded skill from this session",
        ),
    ),
)

#: ``/plan``: report the current plan, or export it as a Markdown document
#: (the authoritative detail source) or a Mermaid flowchart (the concise,
#: cross-referencing diagram).  A session-state command: it writes a file and
#: changes no graph state, so it persists nothing in the checkpoint or the chat.
_PLAN_COMMAND = Command(
    name="plan",
    summary="Show the current plan or export it as Markdown or Mermaid",
    side="server",
    klass="session-state",
    persists="none",
    while_streaming="block",
    arg_hint="[markdown|mermaid] [path]",
    subcommands=(
        Subcommand(
            name="markdown",
            summary="Write the plan as a Markdown document",
            arg_hint="[path]",
        ),
        Subcommand(
            name="mermaid",
            summary="Write the plan as a Mermaid flowchart",
            arg_hint="[path]",
        ),
    ),
)

#: ``/compact``: summarise the old conversation now.  Registered only when
#: conversation memory is enabled (it hands off to the compaction node); the
#: handoff keeps the command out of the LLM's message history (checkpoint).
_COMPACT_COMMAND = Command(
    name="compact",
    summary="Summarise and shorten the conversation memory",
    side="server",
    klass="workflow",
    persists="checkpoint",
    while_streaming="block",
)

#: ``/init``: generate project guidance (``AGENTS.md``).  A workflow command
#: that hands off *back into the normal path* with a synthesised query, so the
#: ordinary agent loop explores the project and writes the file.  ``persists``
#: is ``message`` so the (replaced) init turn stays in the model's history.
_INIT_COMMAND = Command(
    name="init",
    summary="Generate project guidance (AGENTS.md)",
    side="server",
    klass="workflow",
    persists="message",
    while_streaming="block",
)

#: The synthesised query ``/init`` runs as a normal task.  Deliberately
#: bounded and conservative so the agent does not invent commands.
_INIT_PROMPT = (
    "Generate project guidance for future coding agents: create or update an "
    "AGENTS.md file at the project root. First explore the repository (the "
    "README, the build/package configuration, the top-level source layout, "
    "and any existing AGENTS.md or CLAUDE.md), then write a concise AGENTS.md "
    "covering the project layout, the build/test/lint commands, the code "
    "conventions, and important gotchas. Keep it short and accurate; do not "
    "invent commands or conventions you have not verified."
)

#: Server-side commands that are documented but not implemented yet.
#: Registered so the command node can reply "not implemented yet" to a direct
#: client; the public catalogue filters them out (``CommandRegistry.available``).
_STUB_COMMANDS: tuple[Command, ...] = (
    Command(
        name="file",
        summary="Add a backend file to the session context",
        side="server",
        klass="workflow",
        persists="checkpoint",
        while_streaming="block",
        arg_hint="<path>",
        implemented=False,
    ),
    Command(
        name="webfetch",
        summary="Fetch a URL into the session context",
        side="server",
        klass="workflow",
        persists="checkpoint",
        while_streaming="block",
        arg_hint="<url>",
        implemented=False,
    ),
    Command(
        name="run",
        summary="Run a shell command via the run_command tool",
        side="server",
        klass="workflow",
        persists="message",
        while_streaming="block",
        arg_hint="<command>",
        implemented=False,
    ),
)


def _handle_mode(source_available: bool) -> GraphCommandHandler:
    """Return the ``/mode`` graph handler (ADR-0030).

    With no argument, reports the current mode; with ``general`` or
    ``scientific``, resolves and writes it.  Resolution never silently
    downgrades: a scientific request without a curated source keeps the
    explanatory ``note`` (the checkpointed state records it).  Switching is
    one-way (ADR-0030 invariant 5): a general-mode session refuses a
    scientific upgrade without writing ``mode``, while a scientific ->
    general downgrade is allowed and records its reason.

    :param source_available: Whether a curated knowledge source is configured.
    :returns: The handler.
    """

    def handler(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
        requested = (parsed.args[0] if parsed.args else "").strip().lower()
        logger.debug(f"command /mode: {requested = }")
        current = getattr(state, "mode", None)
        if not requested:
            resolved = getattr(current, "resolved", "general")
            requested_now = getattr(current, "requested", "general")
            logger.debug(f"command /mode (report): {resolved = } {requested_now = }")
            message = f"Operating mode: {resolved} (requested: {requested_now})."
            return GraphCommandResult(message=message)
        if requested not in ("general", "scientific"):
            logger.warning(f"command /mode: unknown mode {requested!r}")
            return GraphCommandResult(
                message=f"Unknown mode: {requested}. Use general or scientific."
            )
        if mode_upgrade_refused(current, requested):
            # One-way switch (ADR-0030 invariant 5): refuse without writing
            # ``mode``, so the general-mode session is left exactly as it was.
            logger.debug(
                f"command /mode: refusing upgrade to scientific "
                f"({MODE_UPGRADE_REFUSED})"
            )
            return GraphCommandResult(
                message=MODE_UPGRADE_REFUSED_MESSAGE,
                summary=MODE_UPGRADE_REFUSED_MESSAGE,
                details={
                    "error_code": MODE_UPGRADE_REFUSED,
                    "requested": requested,
                    "resolved": getattr(current, "resolved", "general"),
                },
            )
        resolved, note = decide_mode(requested, source_available=source_available)
        if (
            requested == "general"
            and getattr(current, "resolved", "general") == "scientific"
        ):
            # Explicit downgrade (ADR-0030 invariant 5): allowed, but the
            # reason is recorded on ``mode`` and the session stays locked to
            # general.  Earlier verdicts and labels are left untouched.
            reason = parsed.raw_args.strip()
            if reason[: len(requested)].lower() == requested:
                reason = reason[len(requested) :].strip()
            note = (
                f"Downgraded to general mode at your request. Reason: {reason}. "
                f"Earlier scientific results stay unverified."
                if reason
                else MODE_DOWNGRADE_NOTE
            )
            logger.debug(f"command /mode: downgrade to general, {note = }")
        mode = Mode(
            requested=requested,
            resolved=resolved,
            assurance="unverified",
            note=note,
            general_locked=bool(getattr(current, "general_locked", False))
            or resolved == "general",
        )
        message = note or f"Operating mode set to {resolved}."
        logger.debug(f"command /mode: requested={requested} -> {resolved}")
        return GraphCommandResult(
            updates={"mode": mode},
            message=message,
            summary=message,
            details={"requested": requested, "resolved": resolved},
        )

    return handler


def _handle_access(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
    """Handle ``/access`` (ADR-0037).

    With no argument, reports the current tool access level; with
    ``read_only`` or ``full``, writes it.  The level gates which tools the
    planner may use (``read_only`` is fail-closed: an unannotated tool is not
    permitted).

    :param state: The graph state.
    :param parsed: The parsed command.
    :returns: The command result.
    """
    requested = (parsed.args[0] if parsed.args else "").strip().lower()
    logger.debug(f"command /access: {requested = }")
    if not requested:
        current = getattr(state, "access_level", DEFAULT_ACCESS_LEVEL)
        logger.debug(f"command /access (report): {current = }")
        return GraphCommandResult(message=f"Tool access level: {current}.")
    if requested not in ("read_only", "full"):
        logger.warning(f"command /access: unknown access level {requested!r}")
        return GraphCommandResult(
            message=f"Unknown access level: {requested}. Use read_only or full."
        )
    message = f"Tool access level set to {requested}."
    logger.debug(f"command /access: set access_level={requested}")
    return GraphCommandResult(
        updates={"access_level": requested},
        message=message,
        summary=message,
        details={"access_level": requested},
    )


def _handle_cwd(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
    """Handle ``/cwd``: show or set the session project root.

    With no argument, reports the effective root (the checkpointed
    ``project_root``, or the process working directory when unset).  With a
    path, resolves it (relative to the current root), requires an existing
    directory, and writes it to ``state.project_root``.  The root is the file
    tools' boundary and default directory.

    Setting a root also reconciles discovery against it immediately, so the
    previous root's ``AGENTS.md``/``CLAUDE.md`` does not persist in the session
    (otherwise it would only be refreshed on the next turn's
    ``InitGraphState``).

    :param state: The graph state.
    :param parsed: The parsed command.
    :returns: The command result.
    """
    arg = " ".join(parsed.args).strip()
    current = getattr(state, "project_root", "") or str(Path.cwd())
    logger.debug(f"command /cwd: {arg = } {current = }")
    if not arg:
        return GraphCommandResult(message=f"Project root: {current}.")
    base = Path(getattr(state, "project_root", "") or Path.cwd())
    candidate = Path(arg).expanduser()
    if not is_absolute_path(candidate):
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except (OSError, RuntimeError) as exc:
        logger.warning(f"command /cwd: cannot resolve {arg!r}: {exc}")
        return GraphCommandResult(message=f"Cannot resolve {arg!r}: {exc}")
    if not resolved.is_dir():
        logger.warning(f"command /cwd: not a directory {resolved}")
        return GraphCommandResult(message=f"Not a directory: {resolved}.")
    # Reconcile discovery with the new root now, so a stale instruction file
    # from the previous root is dropped in the same turn.
    current_discovery = getattr(state, "discovery_persistent", None) or Discovery()
    discovery = refresh_project_files(current_discovery, resolved)
    message = f"Project root set to {resolved}."
    logger.debug(f"command /cwd: set project_root={resolved}")
    return GraphCommandResult(
        updates={"project_root": str(resolved), "discovery_persistent": discovery},
        message=message,
        summary=message,
        details={"project_root": str(resolved)},
    )


def _paths_details(state: BaseModel, action: str) -> dict[str, Any]:
    """Return inspect details for a ``/paths`` action."""
    return {
        "action": action,
        "project_root": str(resolve_project_root(getattr(state, "project_root", ""))),
        "allowed_dirs": list(getattr(state, "allowed_dirs", []) or []),
        "allowed_files": list(getattr(state, "allowed_files", []) or []),
    }


def _handle_paths(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
    """Show or manage the session-scoped permitted paths (ADR-0007/0047).

    A bare ``/paths`` opens the generic state editor (``allowed_dirs`` and
    ``allowed_files``); ``list`` is the non-interactive form.  ``add`` requires
    an existing directory outside the project root; ``remove`` revokes an exact
    directory or sensitive-file approval.  All approvals are thread-scoped.
    """
    root = resolve_project_root(getattr(state, "project_root", ""))
    dirs = list(getattr(state, "allowed_dirs", []) or [])
    files = list(getattr(state, "allowed_files", []) or [])
    verb = parsed.verb
    logger.debug(
        f"command /paths: {verb = } {parsed.args = } {root = } {dirs = } {files = }"
    )

    if verb == "":
        values = edit_state_fields(
            title="Manage permitted paths",
            description=(
                "Session-scoped approvals; the project root is always permitted. "
                f"Project root: {root}"
            ),
            fields=[
                StateField(
                    key="allowed_dirs",
                    label="Allowed directories",
                    kind="path_list",
                    value=dirs,
                    help="Directories outside the project root that tools may access this session.",
                    addable=True,
                    removable=True,
                ),
                StateField(
                    key="allowed_files",
                    label="Allowed sensitive files",
                    kind="path_list",
                    value=files,
                    help="Credential-bearing files approved for this session. Additions go through the tool approval prompt.",
                    addable=False,
                    removable=True,
                ),
            ],
        )
        if values is None:
            return GraphCommandResult(
                message="No changes made.",
                summary="Permitted paths unchanged",
                details=_paths_details(state, "cancel"),
            )
        raw_dirs = values.get("allowed_dirs")
        raw_files = values.get("allowed_files")
        new_dirs, ignored = normalise_allowed_dirs(
            root, raw_dirs if isinstance(raw_dirs, list) else []
        )
        new_files = normalise_allowed_files(
            files, raw_files if isinstance(raw_files, list) else files
        )
        updates: dict[str, Any] = {}
        if new_dirs != dirs:
            updates["allowed_dirs"] = new_dirs
        if new_files != files:
            updates["allowed_files"] = new_files
        if not updates:
            message = "No changes made."
        else:
            message = (
                f"Updated permitted paths: {len(new_dirs)} director"
                f"{'y' if len(new_dirs) == 1 else 'ies'} and "
                f"{len(new_files)} sensitive file"
                f"{'' if len(new_files) == 1 else 's'}."
            )
        if ignored:
            message += "\nIgnored: " + "; ".join(ignored)
        return GraphCommandResult(
            updates=updates,
            message=message,
            summary=message.splitlines()[0],
            details={
                **_paths_details(state, "edit"),
                "ignored": ignored,
            },
        )

    if verb == "list":
        return GraphCommandResult(
            message=format_allowed_paths(root, dirs, files),
            summary="Permitted paths",
            details=_paths_details(state, "list"),
        )

    if verb == "add":
        raw = " ".join(parsed.args).strip()
        if not raw:
            return GraphCommandResult(message="Usage: /paths add <dir>")
        resolved, error = normalise_directory(root, raw)
        if resolved is None:
            return GraphCommandResult(message=error)
        covering = find_covering_dir(dirs, Path(resolved))
        if covering is not None:
            message = f"{resolved} is already permitted by {covering}."
            return GraphCommandResult(
                message=message,
                summary=message,
                details=_paths_details(state, "add"),
            )
        new_dirs = [*dirs, resolved]
        message = f"Allowed directory for this session: {resolved}"
        return GraphCommandResult(
            updates={"allowed_dirs": new_dirs},
            message=message,
            summary=message,
            details={**_paths_details(state, "add"), "added": resolved},
        )

    if verb == "remove":
        raw = " ".join(parsed.args).strip()
        if not raw:
            return GraphCommandResult(message="Usage: /paths remove <path>")
        try:
            resolved = resolve_user_path(raw, root)
        except (OSError, RuntimeError) as exc:
            return GraphCommandResult(message=f"Cannot resolve {raw!r}: {exc}")
        if resolved == root:
            return GraphCommandResult(
                message="The project root is changed with /cwd, not /paths."
            )

        entry = find_matching_entry(dirs, resolved)
        if entry is not None:
            new_dirs = [path for path in dirs if path != entry]
            message = f"Revoked session directory approval: {entry}"
            return GraphCommandResult(
                updates={"allowed_dirs": new_dirs},
                message=message,
                summary=message,
                details={**_paths_details(state, "remove"), "removed": entry},
            )
        entry = find_matching_entry(files, resolved)
        if entry is not None:
            new_files = [path for path in files if path != entry]
            message = f"Revoked session sensitive-file approval: {entry}"
            return GraphCommandResult(
                updates={"allowed_files": new_files},
                message=message,
                summary=message,
                details={**_paths_details(state, "remove"), "removed": entry},
            )
        covering = find_covering_dir(dirs, resolved)
        if covering is not None:
            message = (
                f"{resolved} is covered by the directory approval {covering}; "
                "remove that entry instead."
            )
            return GraphCommandResult(
                message=message,
                summary=message,
                details=_paths_details(state, "remove"),
            )
        message = f"Not a session-permitted path: {resolved}"
        return GraphCommandResult(
            message=message,
            summary=message,
            details=_paths_details(state, "remove"),
        )

    # ``resolve_subcommand`` rejects unknown verbs before the handler runs.
    return GraphCommandResult(message=f"Unknown /paths subcommand: {verb}")


def _handle_compact(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
    """Handle ``/compact``: summarise the old conversation now (ADR-0047).

    Hands off to the app's compaction node via ``route="compact"``.  The
    message is a neutral fallback: the compaction node overwrites it with a
    confirmation only when it actually produces a summary, so a session with
    nothing old to fold keeps the fallback.  The outcome is always reported in
    the inspection pane by the node.

    :param state: The graph state.
    :param parsed: The parsed command.
    :returns: The command result carrying the handoff route.
    """
    logger.debug("command /compact: handing off to the compaction node")
    return GraphCommandResult(
        message="Nothing to compact yet.",
        summary="Compacting the conversation memory",
        route="compact",
    )


def _handle_init(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
    """Handle ``/init``: generate project guidance via the normal agent loop.

    Rather than a dedicated node, this hands off *back into the normal path*
    (``route="init"``) with the query replaced by :data:`_INIT_PROMPT`, so the
    ordinary planner/tool loop explores the project and writes ``AGENTS.md``.
    The trailing ``/init`` turn (appended by ``InitGraphState``) is replaced by
    the prompt so the model's memory reads coherently; the normal path sets the
    user-facing message.

    :param state: The graph state.
    :param parsed: The parsed command.
    :returns: The command result carrying the handoff route and prompt query.
    """
    logger.debug("command /init: handing off to the normal path with the prompt")
    messages = list(getattr(state, "messages", []) or [])
    query = getattr(state, "query", "")
    if messages and getattr(messages[-1], "content", None) == query:
        messages = [*messages[:-1], HumanMessage(content=_INIT_PROMPT)]
    return GraphCommandResult(
        summary="Generating project guidance (AGENTS.md)",
        updates={"query": _INIT_PROMPT, "messages": messages},
        route="init",
    )


#: Export verb -> file extension (and therefore the generated filename) for
#: the ``/plan`` subcommands.
_PLAN_SUFFIXES: dict[str, str] = {"markdown": "md", "mermaid": "mmd"}


def _plan_slug(state: BaseModel) -> str:
    """Return the base name used for a plan export title.

    The goal is the only user-facing name the graph state carries, so it
    becomes the document title: one line and bounded.  The default filename is
    derived from the chat name by :func:`_plan_filename` instead.

    :param state: The graph state.
    :returns: The bounded goal text (possibly empty).
    """
    goal = getattr(state, "goal", None)
    return truncate_plan_goal(getattr(goal, "goal", "") or "", max_chars=40)


def _current_chat_name() -> str:
    """Return the active chat's name from the per-run LangGraph config.

    Mirrors :func:`klea_utils.nodes.base._current_session_id`: the API puts
    the chat's display title (or its id when untitled) in ``configurable`` for
    the run so server-side commands can name exports after the session.

    :returns: The chat name/id, or ``""`` outside a run.
    """
    try:
        from langgraph.config import get_config

        config = get_config()
    except Exception:  # noqa: BLE001 - no run context (e.g. unit tests)
        return ""
    configurable = (config or {}).get("configurable", {}) or {}
    return str(configurable.get("chat_name") or configurable.get("chat_id") or "")


def _plan_filename(verb: str, *, chat_name: str = "") -> str:
    """Return the export filename for *verb*, e.g. ``My-session-plan.md``.

    Mirrors the ``/export`` filename: the stem is the sanitised chat name
    (falling back to ``klea-session`` when the name is empty or has no usable
    characters) with a ``-plan`` suffix, and *verb* selects the extension.

    :param verb: ``markdown`` or ``mermaid``.
    :param chat_name: The active chat's name (empty to fall back).
    :returns: A filesystem-safe ``<chat-name>-plan.<ext>`` filename.
    """
    suffix = _PLAN_SUFFIXES.get(verb, "md")
    stem = export_filename(chat_name).removesuffix(".md")
    return export_filename(f"{stem}-plan", suffix=suffix)


def _plan_output_dir(state: BaseModel) -> Path:
    """Return the directory a default plan export is written to.

    Matches the default location of ``/export``: the session project root when
    the state carries one, else the process working directory.

    :param state: The graph state.
    :returns: The directory a default export is written into.
    """
    base = getattr(state, "project_root", "") or Path.cwd()
    return Path(base).expanduser()


def _plan_target(state: BaseModel, verb: str, arg: str, *, chat_name: str = "") -> Path:
    """Return the file a ``/plan markdown|mermaid`` export writes.

    An explicit *arg* overrides the default location: a path that names an
    existing directory (or ends in a separator) takes the generated filename,
    anything else is used as the file path itself.  A relative path resolves
    against the session project root.

    :param state: The graph state.
    :param verb: ``markdown`` or ``mermaid``.
    :param arg: The user-supplied path argument (``""`` for the default).
    :param chat_name: The active chat's name (used for the generated filename).
    :returns: The target file path.
    """
    if not arg:
        return _plan_output_dir(state) / _plan_filename(verb, chat_name=chat_name)
    candidate = Path(arg).expanduser()
    if not is_absolute_path(candidate):
        base = getattr(state, "project_root", "") or Path.cwd()
        candidate = Path(base).expanduser() / candidate
    if arg.rstrip().endswith(("/", "\\")) or candidate.is_dir():
        return candidate / _plan_filename(verb, chat_name=chat_name)
    return candidate


def _handle_plan(
    state: BaseModel, parsed: ParsedCommand, *, chat_name: str = ""
) -> GraphCommandResult:
    """Handle ``/plan``: report the plan, or export it to a file.

    With no verb it reports the plan's status, progress and version, plus the
    export usage.  ``markdown`` writes the authoritative detail document
    (:func:`klea_agent.plan_export.plan_markdown`); ``mermaid`` writes the
    concise flowchart that cross-references it
    (:func:`klea_agent.plan_export.plan_mermaid`).  Both resolve their target
    via :func:`_plan_target` -- the project root by default, an explicit path
    argument when given -- write UTF-8, and report the absolute path.  The
    default filename is derived from the active chat's name, matching
    ``/export``.

    An absent plan, a plan with no steps, an unknown verb and a failed write
    are reported as clean messages rather than raised.

    :param state: The graph state.
    :param parsed: The parsed command (its ``verb`` selects the action).
    :param chat_name: The active chat's name (resolved from the run config
        when empty).
    :returns: The command result.
    """
    if not chat_name:
        chat_name = _current_chat_name()
    verb = parsed.verb
    plan = getattr(state, "plan", None)
    steps = list(getattr(plan, "step_list", []) or [])
    logger.debug(f"command /plan: {verb = } {parsed.args = } {len(steps) = }")

    if verb == "":
        if plan is None or not steps:
            message = "No plan yet. Run a task first, then /plan exports it."
            return GraphCommandResult(
                message=message,
                summary=message,
                details={"action": "status", "steps": 0},
            )
        heading = getattr(plan, "status_heading", None)
        progress = str(heading()) if callable(heading) else "Plan"
        status = getattr(plan, "status", "") or "unknown"
        version = getattr(plan, "plan_version", 0)
        message = (
            f"{progress} - status: {status}, version {version}.\n"
            "Export it with /plan markdown [path] or /plan mermaid [path]."
        )
        return GraphCommandResult(
            message=message,
            summary=progress,
            details={
                "action": "status",
                "status": status,
                "version": version,
                "steps": len(steps),
            },
        )

    if verb not in _PLAN_SUFFIXES:
        # ``resolve_subcommand`` rejects unknown verbs before the handler runs;
        # keep a fail-closed branch for safety.
        return GraphCommandResult(message=f"Unknown /plan subcommand: {verb}")

    if plan is None or not steps:
        message = "The current plan has no steps to export."
        return GraphCommandResult(
            message=message,
            summary=message,
            details={"action": verb, "steps": 0},
        )

    arg = " ".join(parsed.args).strip()
    target = _plan_target(state, verb, arg, chat_name=chat_name)
    title = _plan_slug(state)
    if verb == "markdown":
        document = plan_markdown(
            plan,
            goal=getattr(state, "goal", None),
            history=list(getattr(state, "plan_history", []) or []),
            step_evidence=dict(getattr(state, "step_evidence", {}) or {}),
            claim_verification=dict(getattr(state, "claim_verification", {}) or {}),
            title=title,
        )
    else:
        document = plan_mermaid(
            plan,
            title=title,
            markdown_name=_plan_filename("markdown", chat_name=chat_name),
        )
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(document, encoding="utf-8")
    except OSError as exc:
        logger.warning(f"command /plan {verb}: cannot write {target}: {exc}")
        message = f"Cannot write the plan export to {target}: {exc}"
        return GraphCommandResult(
            message=message,
            summary=message,
            details={"action": verb, "path": str(target)},
        )
    resolved = target.resolve()
    logger.info(f"command /plan {verb}: wrote {len(document)} chars to {resolved}")
    message = f"Plan exported to {resolved}."
    details: dict[str, Any] = {
        "action": verb,
        "path": str(resolved),
        "bytes": len(document),
    }
    return GraphCommandResult(
        message=message,
        summary=message.splitlines()[0],
        details=details,
    )


def group_tools_by_server(
    server_names: Iterable[str], tool_names: Iterable[str]
) -> dict[str, list[str]]:
    """Group tool names under the MCP server that owns them.

    Matches :meth:`klea_utils.graph.base.BaseLangGraph._build_tools_info`:
    with a single server every tool belongs to it; with several servers a
    tool name must start with ``{server}_``.

    :param server_names: Configured MCP server ids, in display order.
    :param tool_names: Flat tool names from ``tools_info``.
    :returns: ``{server: [tool, ...]}`` (sorted tool lists; empty when a
        server exposed nothing).
    """
    names = list(server_names)
    tools = sorted(tool_names)
    grouped: dict[str, list[str]] = {name: [] for name in names}
    if not names:
        return grouped
    if len(names) == 1:
        grouped[names[0]] = tools
        return grouped
    for tool in tools:
        for server in names:
            if tool.startswith(f"{server}_"):
                grouped[server].append(tool)
                break
    return grouped


def format_mcp_servers(
    server_names: Iterable[str],
    tools_by_server: Mapping[str, Iterable[str]],
    disabled: Iterable[str] = (),
) -> str:
    """Return the user-facing MCP server listing for ``/mcp``.

    The reply is rendered as Markdown by both frontends, so server and tool
    names are code spans (a ``_`` in ``read_file`` is not read as emphasis)
    and each server's tools form a real list, set off by blank lines so the
    lines are not joined into one paragraph.  Servers disabled for the chat
    are marked ``(disabled)``.
    """
    names = list(server_names)
    if not names:
        return "No MCP servers configured."
    disabled_names = set(disabled)
    lines = [f"MCP servers ({len(names)}):"]
    for name in names:
        tools = list(tools_by_server.get(name, ()))
        marker = " (disabled)" if name in disabled_names else ""
        lines.extend(["", f"`{name}`{marker}:", ""])
        if tools:
            lines.extend(f"- `{tool}`" for tool in tools)
        else:
            lines.append("- (no tools)")
    return "\n".join(lines)


def _handle_mcp(
    server_names: tuple[str, ...],
    tools_by_server: Mapping[str, list[str]],
) -> GraphCommandHandler:
    """Return the ``/mcp`` graph handler (issue 226).

    Bare ``/mcp`` and ``/mcp list`` report the servers and tools known at
    graph setup, marking the ones disabled for this chat.  ``enable`` and
    ``disable`` take a configured server name and update the session's
    ``disabled_mcp_servers``: a disabled server's tools are hidden from the
    planner and picker and refused at dispatch.  The server process itself
    keeps running.  Runtime add/remove is not implemented yet.
    """

    def handler(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
        verb = parsed.verb
        disabled = list(getattr(state, "disabled_mcp_servers", []) or [])
        logger.debug(
            f"command /mcp: {verb = } {parsed.args = } "
            f"servers={list(server_names)} {disabled = }"
        )
        if verb in ("", "list"):
            message = format_mcp_servers(server_names, tools_by_server, disabled)
            return GraphCommandResult(
                message=message,
                summary="MCP servers",
                details={
                    "action": "list",
                    "servers": list(server_names),
                    "disabled": disabled,
                    "tools": {
                        name: list(tools_by_server.get(name, ()))
                        for name in server_names
                    },
                },
            )
        if verb not in ("enable", "disable"):
            # ``resolve_subcommand`` rejects unknown verbs before dispatch;
            # keep a fail-closed branch for safety.
            return GraphCommandResult(message=f"Unknown /mcp subcommand: {verb}")
        requested = " ".join(parsed.args).strip()
        if not requested:
            return GraphCommandResult(message=f"Usage: /mcp {verb} <server>")
        # Server ids are matched case-insensitively and stored as configured.
        by_lower = {name.lower(): name for name in server_names}
        server = by_lower.get(requested.lower())
        if server is None:
            configured = ", ".join(server_names) or "none"
            logger.warning(f"command /mcp {verb}: unknown server {requested!r}")
            return GraphCommandResult(
                message=(
                    f"Unknown MCP server: {requested}. Configured servers: "
                    f"{configured}."
                )
            )
        if verb == "disable":
            if server in disabled:
                return GraphCommandResult(
                    message=f"MCP server '{server}' is already disabled in this chat."
                )
            new_disabled = [
                name for name in server_names if name in disabled or name == server
            ]
            message = (
                f"MCP server '{server}' disabled for this chat; its tools will "
                "not be used."
            )
            if len(new_disabled) == len(server_names):
                message += " No MCP servers are enabled in this chat now."
        else:
            if server not in disabled:
                return GraphCommandResult(
                    message=f"MCP server '{server}' is already enabled in this chat."
                )
            new_disabled = [name for name in disabled if name != server]
            message = f"MCP server '{server}' enabled for this chat."
        logger.debug(f"command /mcp {verb}: disabled_mcp_servers={new_disabled}")
        return GraphCommandResult(
            updates={"disabled_mcp_servers": new_disabled},
            message=message,
            summary=message,
            details={
                "action": verb,
                "server": server,
                "disabled": new_disabled,
            },
        )

    return handler


def _discovery_item(body: SkillBody) -> DiscoveryItem:
    """Build the agent's skill-tagged discovery item from a loaded body.

    The shared loader returns a schema-free :class:`SkillBody`; this converts it
    into the agent's :class:`DiscoveryItem` with ``source`` set to the skill
    name, ``content`` to the bounded body and the skill provenance tags, so the
    item survives an instruction-file refresh and ``/skills unload`` can remove
    exactly the skill items.  The tag fields are set only when the installed
    schema provides them.

    :param body: The body returned by
        :func:`klea_utils.skills.loading.load_skill`.
    :returns: The skill-tagged discovery item.
    """

    fields = getattr(DiscoveryItem, "model_fields", None)
    if fields is None:
        fields = getattr(DiscoveryItem, "__fields__", {})

    kwargs: dict[str, Any] = {"source": body.name, "content": body.body}
    if fields:
        if "origin" in fields:
            kwargs["origin"] = SKILL_ORIGIN
        if "is_skill" in fields:
            kwargs["is_skill"] = True

    try:
        item = DiscoveryItem(**kwargs)
    except TypeError:
        item = DiscoveryItem(source=body.name, content=body.body)

    for attribute, value in (("origin", SKILL_ORIGIN), ("is_skill", True)):
        try:
            setattr(item, attribute, value)
        except (AttributeError, TypeError, ValueError):
            logger.debug(f"DiscoveryItem does not accept attribute {attribute}")

    return item


def _loaded_skill_names(items: Iterable[Any]) -> list[str]:
    """Return the source names of the skill items in *items*.

    Skill bodies are tagged with ``origin=skill`` when they are injected, so
    this reads the provenance rather than re-resolving the catalog.

    :param items: The discovery item collection.
    :returns: Loaded skill names, in the order they were injected.
    """
    return [
        str(getattr(item, "source", ""))
        for item in items
        if getattr(item, "origin", "") == SKILL_ORIGIN
    ]


def _handle_skills(
    *,
    max_loaded: int = DEFAULT_MAX_LOADED,
    body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
) -> GraphCommandHandler:
    """Return the ``/skills`` graph handler (ADR-0063).

    Bare ``/skills`` and ``/skills list`` report the skills loaded for the
    session.  ``load`` resolves a name through the shared loader, appends the
    skill-tagged body to ``discovery_persistent`` and reports the scope and any
    truncation; ``unload`` removes one loaded skill and ``clear`` removes them
    all.  No model is called: the loader's bounds and provenance are the same
    ones the Planner's skill tool call uses.

    :param max_loaded: Configured cap on concurrently loaded skill bodies.
    :param body_char_limit: Configured character budget per skill body.
    :returns: The handler.
    """

    def handler(state: BaseModel, parsed: ParsedCommand) -> GraphCommandResult:
        verb = parsed.verb or "list"
        current = getattr(state, "discovery_persistent", None)
        # A fresh Discovery keeps the state update immutable: the loader helper
        # mutates the collection it is handed, never the checkpointed one.
        discovery = Discovery(items=list(getattr(current, "items", None) or []))
        project_root = getattr(state, "project_root", "") or None
        loaded = _loaded_skill_names(discovery.items)
        logger.debug(f"command /skills: {verb = } {parsed.args = } {loaded = }")

        if verb == "list":
            if not loaded:
                message = "No skills loaded in this session."
            else:
                lines = [f"Skills loaded ({len(loaded)}/{max_loaded}):"]
                lines.extend(f"- `{name}`" for name in loaded)
                message = "\n".join(lines)
            return GraphCommandResult(
                message=message,
                summary="Loaded skills",
                details={
                    "action": "list",
                    "loaded": loaded,
                    "max_loaded": max_loaded,
                },
            )

        if verb == "load":
            requested = " ".join(parsed.args).strip()
            if not requested:
                return GraphCommandResult(message="Usage: /skills load <name>")
            catalog = discover_skills(project_root=project_root)
            try:
                skill = resolve_skill(requested, catalog=catalog)
            except SkillValidationError as exc:
                # The resolver lists close matches for an unknown name.
                return GraphCommandResult(message=str(exc))
            details: dict[str, Any] = {
                "action": "load",
                "skill": skill.name,
                "loaded": loaded,
                "max_loaded": max_loaded,
            }
            if skill.name in loaded:
                message = f"Skill '{skill.name}' is already loaded."
                return GraphCommandResult(
                    message=message, summary=message, details=details
                )
            if len(loaded) >= max_loaded:
                message = (
                    f"Cannot load '{skill.name}': the session already has "
                    f"{len(loaded)} of at most {max_loaded} skills loaded. "
                    "Unload one with /skills unload <name> first."
                )
                return GraphCommandResult(
                    message=message, summary=message, details=details
                )
            try:
                body = load_skill(
                    skill.name, catalog=catalog, body_char_limit=body_char_limit
                )
            except SkillValidationError as exc:
                return GraphCommandResult(message=str(exc))
            discovery.items.append(_discovery_item(body))
            truncated = OMISSION_MARKER in body.body
            scope = getattr(skill.scope, "value", str(skill.scope))
            message = f"Loaded skill '{skill.name}' (scope: {scope})."
            if scope != "project":
                # A non-project skill is outside the project root the user
                # opened; loading it here is the explicit trust confirmation.
                message += (
                    f" Its body comes from the {scope} scope; loading it "
                    "confirms that source is trusted for this session."
                )
            if truncated:
                message += f" The body was truncated at {body_char_limit} characters."
            new_loaded = [*loaded, skill.name]
            details.update(
                {
                    "scope": scope,
                    "truncated": truncated,
                    "body_char_limit": body_char_limit,
                    "loaded": new_loaded,
                }
            )
            return GraphCommandResult(
                updates={"discovery_persistent": discovery},
                message=message,
                summary=message,
                details=details,
            )

        if verb == "unload":
            requested = " ".join(parsed.args).strip()
            if not requested:
                return GraphCommandResult(message="Usage: /skills unload <name>")
            removed = remove_skill_items(discovery, requested)
            new_loaded = _loaded_skill_names(discovery.items)
            details = {
                "action": "unload",
                "skill": requested,
                "removed": removed,
                "loaded": new_loaded,
                "max_loaded": max_loaded,
            }
            if removed == 0:
                message = f"Skill '{requested}' is not loaded in this session."
                return GraphCommandResult(
                    message=message, summary=message, details=details
                )
            message = f"Unloaded skill '{requested}'."
            return GraphCommandResult(
                updates={"discovery_persistent": discovery},
                message=message,
                summary=message,
                details=details,
            )

        if verb == "clear":
            removed = remove_skill_items(discovery)
            details = {
                "action": "clear",
                "removed": removed,
                "loaded": [],
                "max_loaded": max_loaded,
            }
            if removed == 0:
                message = "No skills loaded in this session."
                return GraphCommandResult(
                    message=message, summary=message, details=details
                )
            message = f"Removed {removed} loaded skill{'s' if removed != 1 else ''}."
            return GraphCommandResult(
                updates={"discovery_persistent": discovery},
                message=message,
                summary=message,
                details=details,
            )

        # ``resolve_subcommand`` rejects unknown verbs before dispatch.
        return GraphCommandResult(message=f"Unknown /skills subcommand: {verb}")

    return handler


def build_agent_commands(
    *,
    source_available: bool,
    disabled: Iterable[str] = (),
    memory: bool = True,
    mcp_servers: Iterable[str] = (),
    mcp_tools: Iterable[str] = (),
    skills_max_loaded: int = DEFAULT_MAX_LOADED,
    skills_body_char_limit: int = DEFAULT_BODY_CHAR_LIMIT,
) -> tuple[CommandRegistry, dict[str, GraphCommandHandler]]:
    """Build the agent's server-side command registry and graph handlers.

    :param source_available: Whether a curated knowledge source is configured
        (Scientific mode precondition, ADR-0030).
    :param disabled: Command names the operator disabled (ADR-0047): a disabled
        command is not registered, so it is neither published nor runnable.
    :param memory: Whether conversation memory is enabled.  ``/compact`` is
        registered only when it is (its handoff target, the compaction node,
        exists only then).
    :param mcp_servers: Configured MCP server ids (from ``mcp_config``), used
        by ``/mcp`` to list what is connected.
    :param mcp_tools: Flat tool names from ``tools_info``, grouped under
        *mcp_servers* for the listing.
    :param skills_max_loaded: Cap on concurrently loaded skill bodies for
        ``/skills`` (ADR-0063, from ``general.skills.max_loaded``).
    :param skills_body_char_limit: Character budget for one skill body for
        ``/skills`` (from ``general.skills.body_char_limit``).
    :returns: ``(registry, handlers)`` -- the catalogue and the graph handler
        map the command node dispatches to.
    """
    disabled_names = {name.strip().lower() for name in disabled}
    registry = CommandRegistry()
    commands = [
        _MODE_COMMAND,
        _ACCESS_COMMAND,
        _CWD_COMMAND,
        _PATHS_COMMAND,
        _MCP_COMMAND,
        _SKILLS_COMMAND,
        _PLAN_COMMAND,
        _INIT_COMMAND,
        *_STUB_COMMANDS,
    ]
    if memory:
        commands.append(_COMPACT_COMMAND)
    for command in commands:
        if command.name in disabled_names:
            logger.info(f"session command /{command.name} disabled by config")
            continue
        registry.register(command)
    server_names = tuple(mcp_servers)
    tools_by_server = group_tools_by_server(server_names, mcp_tools)
    handlers: dict[str, GraphCommandHandler] = {}
    if registry.get("mode") is not None:
        handlers["mode"] = _handle_mode(source_available)
    if registry.get("access") is not None:
        handlers["access"] = _handle_access
    if registry.get("cwd") is not None:
        handlers["cwd"] = _handle_cwd
    if registry.get("paths") is not None:
        handlers["paths"] = _handle_paths
    if registry.get("mcp") is not None:
        handlers["mcp"] = _handle_mcp(server_names, tools_by_server)
    if registry.get("skills") is not None:
        handlers["skills"] = _handle_skills(
            max_loaded=skills_max_loaded,
            body_char_limit=skills_body_char_limit,
        )
    if registry.get("plan") is not None:
        handlers["plan"] = _handle_plan
    if registry.get("init") is not None:
        handlers["init"] = _handle_init
    if registry.get("compact") is not None:
        handlers["compact"] = _handle_compact
    logger.debug(f"agent command catalogue: {len(registry.all())} command(s)")
    for _toggle_command in TOGGLE_COMMANDS:
        registry.register(_toggle_command)
    handlers.update(TOGGLE_HANDLERS)
    return registry, handlers
