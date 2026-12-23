#!/usr/bin/env python3
"""
Session-command handling for the TUI frontend (ADR-0047).

The TUI owns its client-side commands and merges them with the **server
catalogue** fetched from ``GET /commands``.  An input beginning with ``/`` is
validated against the merge: a client command runs locally and its output is
rendered as a ``system`` transcript message; a server command is forwarded as
the query (the graph's command node runs it); an unknown command is rejected
locally and never sent.  A leading ``//`` escapes a literal slash.

Capabilities start empty (``devdocs/system/tui.md``): the TUI has no browser
file picker, and local-filesystem/shell capabilities are deferred with the
session-workspace work.

File: klea_utils/ui/tui/components/commands.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from rich.text import Text
from textual.widgets import OptionList
from textual.widgets.option_list import Option

from klea_utils.commands.common import (
    Command,
    CommandContext,
    CommandRegistry,
    CommandResult,
    ParsedCommand,
    parse_command,
    render_help,
)
from klea_utils.ui.export import export_filename, export_timestamp, transcript_markdown

logger = logging.getLogger(__name__)

#: Capabilities the TUI has (ADR-0047).  Empty for now: no file picker, and
#: local-fs/shell capabilities are deferred with the session-workspace work.
TUI_CAPABILITIES: frozenset[str] = frozenset()

#: ``CommandContext.services`` key for the merged registry (used by ``/help``).
_REGISTRY_SERVICE = "registry"

#: ``CommandContext.services`` key for the app hook that opens the session
#: picker (used by ``/sessions``).  The app registers a no-argument callable.
OPEN_SESSIONS_SERVICE = "open_sessions"

#: ``CommandContext.services`` key for the app hook that starts a new chat
#: (used by ``/new``).  The app registers a no-argument callable.
NEW_CHAT_SERVICE = "new_chat"

#: ``CommandContext.services`` key for the app hook that opens the model
#: dialog (used by ``/model``).  The app registers a no-argument callable.
OPEN_MODELS_SERVICE = "open_models"

#: ``CommandContext.services`` key for the app hook that quits the application
#: (used by ``/exit``).  The app registers a no-argument callable that stops
#: any active run, then exits.
EXIT_APP_SERVICE = "exit_app"

#: ``CommandContext.services`` key reserved for an optional app notification
#: when ``/stores`` records this chat's configuration file.  The handler writes
#: the per-chat state directly; a registered one-argument callable receives the
#: absolute path, or ``None`` for ``/stores clear``.
STORES_CONFIG_SERVICE = "stores_config"


def client_commands() -> CommandRegistry:
    """Return the TUI's own client-side commands (ADR-0047).

    :returns: A registry holding the commands the TUI handles itself.
    """
    registry = CommandRegistry()
    registry.register(
        Command(
            name="help",
            summary="List commands, or show one command's usage",
            side="client",
            arg_hint="[command]",
            handler=_handle_help,
        )
    )
    registry.register(
        Command(
            name="sessions",
            summary="List and switch chat sessions",
            side="client",
            while_streaming="block",
            handler=_handle_sessions,
        )
    )
    registry.register(
        Command(
            name="new",
            summary="Start a new chat",
            side="client",
            klass="ui",
            while_streaming="block",
            handler=_handle_new,
        )
    )
    registry.register(
        Command(
            name="model",
            summary="Show or set the models for this chat",
            side="client",
            while_streaming="block",
            handler=_handle_models,
        )
    )
    registry.register(
        Command(
            name="stores",
            summary=(
                "List this chat's stores, remove or enable one, or set or "
                "clear its configuration file"
            ),
            side="client",
            arg_hint="[list|remove <store>|enable <store>|clear|<path>]",
            while_streaming="block",
            handler=_handle_stores,
        )
    )
    registry.register(
        Command(
            name="export",
            summary="Export the session transcript as Markdown",
            side="client",
            klass="ui",
            while_streaming="allow",
            handler=_handle_export,
        )
    )
    registry.register(
        Command(
            name="exit",
            summary="Quit the application",
            side="client",
            while_streaming="allow",
            handler=_handle_exit,
        )
    )
    return registry


def build_catalogue(server_commands: list[dict[str, Any]]) -> CommandRegistry:
    """Merge the client commands with the server catalogue (ADR-0047).

    :param server_commands: Command metadata dicts from ``GET /commands``.
    :returns: The merged registry (client + server).
    """
    registry = client_commands()
    for data in server_commands:
        try:
            registry.register(Command.from_metadata(data))
        except (KeyError, ValueError) as e:
            logger.warning(f"skipping invalid command metadata: {e}")
    return registry


def _handle_help(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Render ``/help`` from the merged registry."""
    registry = context.service(_REGISTRY_SERVICE)
    name = parsed.args[0] if parsed.args else ""
    return render_help(registry, context.capabilities, name=name)


def _handle_sessions(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Open the session picker via the app-provided hook.

    The handler itself renders nothing: opening the modal is the effect.  The
    hook is a no-argument callable the app registers under
    :data:`OPEN_SESSIONS_SERVICE` (it schedules the async action).
    """
    open_sessions = context.service(OPEN_SESSIONS_SERVICE)
    if open_sessions is None:
        return CommandResult.fail("The session picker is not available.")
    open_sessions()
    return CommandResult.ok()


def _handle_new(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Start a new chat via the app-provided hook.

    Like ``/sessions``, the handler renders nothing: switching to a fresh chat
    is the effect.  The hook is registered under :data:`NEW_CHAT_SERVICE`.
    """
    new_chat = context.service(NEW_CHAT_SERVICE)
    if new_chat is None:
        return CommandResult.fail("Starting a new chat is not supported here.")
    logger.debug("command /new: starting a new chat")
    new_chat()
    return CommandResult()


def _handle_models(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Open the model dialog via the app-provided hook.

    Like ``/sessions``, the handler renders nothing: opening the modal is the
    effect.  The hook is registered under :data:`OPEN_MODELS_SERVICE`.
    """
    open_models = context.service(OPEN_MODELS_SERVICE)
    if open_models is None:
        return CommandResult.fail("The model dialog is not available.")
    open_models()
    return CommandResult.ok()


#: Usage line for ``/stores``, advertising its verbs and the path form.
STORES_USAGE = "Usage: /stores [list|remove <store>|enable <store>|clear|<path>]"


def _stores_chat(context: CommandContext) -> Mapping[str, Any]:
    """Return this chat's state entry without creating one.

    Listing must work before the first message, so the chat entry is read
    with :meth:`dict.get` rather than
    :func:`~klea_utils.ui.state.ensure_chat`; an absent chat reads as an empty
    mapping (the deployment default then applies).

    :param context: The command context carrying the chat identity.
    :returns: The chat's state mapping, or an empty mapping.
    """
    from klea_utils.ui.state import chats

    key = f"{context.user_id}:{context.chat_id}"
    chat: Mapping[str, Any] = chats.get(key) or {}
    return chat


def _load_chat_listing(chat: Mapping[str, Any]) -> tuple[Any, str]:
    """Load the chat's store listing, reporting failures as a message.

    :param chat: The chat's state mapping.
    :returns: ``(listing, "")`` on success, or ``(None, error_message)``.
    """
    from klea_utils.stores.listing import list_stores

    try:
        listing = list_stores(chat.get("stores_config"))
    except ValueError as exc:
        return None, f"Stores configuration is unusable: {exc}"
    if listing is None:
        return None, (
            "No stores configuration resolved: use /stores <path> to set one."
        )
    return listing, ""


def _list_chat_stores(chat: Mapping[str, Any]) -> CommandResult:
    """Render the chat's stores as a read-only listing.

    :param chat: The chat's state mapping.
    :returns: The command result carrying the rendered listing, or an error.
    """
    from klea_utils.stores.listing import format_store_listing

    listing, error = _load_chat_listing(chat)
    if error:
        return CommandResult.fail(error)
    disabled = chat.get("disabled_stores") or ()
    return CommandResult.ok(format_store_listing(listing, disabled=disabled))


def _toggle_chat_store(
    context: CommandContext,
    target: str,
    *,
    enabled: bool,
) -> CommandResult:
    """Remove, or re-enable, one configured store for this chat.

    :param context: The command context carrying the chat identity.
    :param target: The store named by the user (a ``<domain>/<store>``
        identifier, or a bare store name that is unique).
    :param enabled: ``True`` to enable the store, ``False`` to remove it.
    :returns: The command result.
    """
    from klea_utils.stores.listing import resolve_store_target
    from klea_utils.ui.state import ensure_chat

    listing, error = _load_chat_listing(_stores_chat(context))
    if error:
        return CommandResult.fail(error)
    resolved = resolve_store_target(listing, target)
    if resolved not in listing.identifiers():
        # ``resolve_store_target`` returns an error message for an unknown or
        # ambiguous target; only a configured identifier can be toggled.
        return CommandResult.fail(resolved)
    stored = ensure_chat(context.user_id, context.chat_id)
    disabled = list(stored.get("disabled_stores") or [])
    present = {identifier.lower() for identifier in disabled}
    if enabled:
        if resolved.lower() not in present:
            return CommandResult.ok(f"Store {resolved} is already enabled.")
        stored["disabled_stores"] = [
            identifier
            for identifier in disabled
            if identifier.lower() != resolved.lower()
        ]
        logger.debug(f"command /stores: enabled {resolved = }")
        return CommandResult.ok(f"Store {resolved} enabled for this session.")
    if resolved.lower() in present:
        return CommandResult.ok(f"Store {resolved} is already removed.")
    disabled.append(resolved)
    stored["disabled_stores"] = disabled
    logger.debug(f"command /stores: removed {resolved = }")
    return CommandResult.ok(f"Store {resolved} removed for this session.")


def _handle_stores(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """List, remove, enable, clear, or set this chat's stores.

    A bare ``/stores`` and ``/stores list`` render the configured stores
    (marking any removed for this session); ``/stores remove <store>`` and
    ``/stores enable <store>`` toggle one configured store for the session;
    ``/stores clear`` resets both the configuration file and the removed
    stores; ``/stores <path>`` sets the chat's configuration file and clears
    the removed stores, which belonged to the previous file.

    Listing reads the chat entry without creating one, so it works before the
    first message; the mutating verbs need an active chat.  Nothing here
    writes to the stores file on disk.
    """
    from klea_utils.ui.state import ensure_chat

    args = [arg.strip() for arg in parsed.args if arg.strip()]
    verb = args[0].lower() if args else ""
    if not args or (len(args) == 1 and verb == "list"):
        return _list_chat_stores(_stores_chat(context))
    if verb in ("remove", "enable"):
        if len(args) != 2:
            return CommandResult.fail(STORES_USAGE)
        if not context.user_id or not context.chat_id:
            return CommandResult.fail("No active chat: /stores needs a chat session.")
        return _toggle_chat_store(context, args[1], enabled=verb == "enable")
    if len(args) != 1:
        return CommandResult.fail(STORES_USAGE)
    if not context.user_id or not context.chat_id:
        return CommandResult.fail("No active chat: /stores needs a chat session.")
    if verb == "clear":
        chat = ensure_chat(context.user_id, context.chat_id)
        chat["stores_config"] = None
        chat["disabled_stores"] = []
        logger.debug("command /stores: cleared the configuration and disabled stores")
        return CommandResult.ok(
            "Stores configuration cleared; using the deployment default."
        )
    value = args[0]
    path = Path(value).expanduser()
    if not path.is_absolute():
        return CommandResult.fail(
            f"Stores configuration path must be absolute: {value}"
        )
    try:
        absolute = Path(os.path.abspath(path))
        absolute.stat()
    except OSError:
        return CommandResult.fail(f"Stores configuration file does not exist: {path}")
    if not absolute.is_file():
        return CommandResult.fail(
            f"Stores configuration path is not a file: {absolute}"
        )
    chat = ensure_chat(context.user_id, context.chat_id)
    chat["stores_config"] = str(absolute)
    chat["disabled_stores"] = []
    logger.debug(f"command /stores: {absolute = }")
    return CommandResult.ok(f"Stores configuration set to {absolute}.")


def _handle_export(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Write the active session's transcript to a Markdown file.

    The web frontend offers the transcript as a browser download; the terminal
    client has no browser, so it writes the same Markdown (rendered by the
    shared :mod:`klea_utils.ui.export` helpers) to ``<slug>.md`` in its current
    working directory and reports the written path.  The durable server history
    is only the curated user/assistant rows; this exports the richer in-session
    transcript (including tool/system blocks) the frontend currently holds.
    """
    from klea_utils.ui.state import ensure_chat

    if not context.chat_id:
        logger.warning("command /export: no active session to export")
        return CommandResult.fail("No active session to export.")
    chat = ensure_chat(context.user_id, context.chat_id)
    messages = chat.get("messages") or []
    if not messages:
        logger.warning(f"command /export: nothing to export {context.chat_id = }")
        return CommandResult.fail("This session has nothing to export yet.")
    title = chat.get("name") or context.chat_id
    content = transcript_markdown(messages, title=title, exported_at=export_timestamp())
    filename = export_filename(title)
    path = Path(filename)
    logger.debug(
        f"command /export: {context.chat_id = } {len(messages) = } "
        f"{filename = } {len(content) = }"
    )
    try:
        path.write_text(content, encoding="utf-8")
    except OSError as e:
        logger.warning(f"command /export: could not write {path = }: {e}")
        return CommandResult.fail(f"Could not write the export to {path}: {e}")
    written = path.resolve()
    logger.info(f"command /export: wrote the transcript to {written}")
    return CommandResult.ok(f"Exported the session transcript to {written}.")


def _handle_exit(context: CommandContext, parsed: ParsedCommand) -> CommandResult:
    """Quit the application via the app-provided hook.

    Like ``/sessions``, the handler renders nothing: quitting is the effect.
    The hook is registered under :data:`EXIT_APP_SERVICE` (it stops any active
    run, then exits).
    """
    exit_app = context.service(EXIT_APP_SERVICE)
    if exit_app is None:
        return CommandResult.fail("Quitting is not supported here.")
    exit_app()
    return CommandResult.ok()


def handle_command(
    text: str,
    catalogue: CommandRegistry | None,
    capabilities: frozenset[str] = TUI_CAPABILITIES,
    services: Mapping[str, Any] | None = None,
    user_id: str | None = None,
    chat_id: str | None = None,
) -> CommandResult | None:
    """Handle *text* as a command if it is one.

    Returns a :class:`CommandResult` for a client command (or an unknown /
    parse-error command) to render locally, or ``None`` when the caller should
    forward the input as a query (a server command, or a non-command).

    :param text: The raw input.
    :param catalogue: The merged command catalogue, or ``None`` if not loaded.
    :param capabilities: The TUI's capabilities.
    :param services: Extra frontend/app hooks for the handler context.
    :param user_id: The active user id, if a chat is open (handlers may need it).
    :param chat_id: The active chat id, if a chat is open.
    :returns: A local result, or ``None`` to forward the input as a query.
    """
    parsed = parse_command(text)
    if parsed is None:
        return None
    if catalogue is None:
        return CommandResult.fail("The command catalogue is not loaded yet; try again.")
    if parsed.error:
        return CommandResult.fail(parsed.error)
    command = catalogue.get(parsed.name) if parsed.name else None
    if command is None:
        return CommandResult.fail(
            f"Unknown command: /{parsed.name}. Type /help for the list."
        )
    if command.side == "server":
        # Forward to the graph: the command node runs it (ADR-0047).
        return None
    merged = {_REGISTRY_SERVICE: catalogue}
    if services:
        merged.update(services)
    context = CommandContext(
        capabilities=capabilities,
        services=merged,
        user_id=user_id or "",
        chat_id=chat_id or "",
    )
    return catalogue.dispatch(parsed, context)


class CommandSuggestions(OptionList):
    """A completion list of matching commands for a ``/prefix`` input."""

    DEFAULT_CSS = """
    CommandSuggestions {
        display: none;
        max-height: 6;
        border: solid $panel;
    }
    """

    @staticmethod
    def matches(
        value: str,
        catalogue: CommandRegistry | None,
        capabilities: frozenset[str] = TUI_CAPABILITIES,
    ) -> list[Command]:
        """Return the available commands matching a ``/prefix`` value.

        Only a leading ``/`` with no space matches (the space ends the
        completion, mirroring the web).

        :param value: The current input value.
        :param catalogue: The merged catalogue, or ``None`` if not loaded.
        :param capabilities: The TUI's capabilities.
        :returns: The matching commands, or ``[]``.
        """
        if catalogue is None:
            return []
        value = value.lstrip()
        if not value.startswith("/") or " " in value:
            return []
        prefix = value[1:].lower()
        return [
            command
            for command in catalogue.available(capabilities)
            if command.name.startswith(prefix)
            or any(alias.startswith(prefix) for alias in command.aliases)
        ]

    @staticmethod
    def _label(command: Command) -> Text:
        """Build the option label (usage + summary)."""
        usage = f"/{command.name}"
        if command.arg_hint:
            usage += f" {command.arg_hint}"
        text = Text(usage, style="bold")
        text.append(f"  {command.summary}", style="dim")
        return text

    def update_for(
        self,
        value: str,
        catalogue: CommandRegistry | None,
        capabilities: frozenset[str] = TUI_CAPABILITIES,
    ) -> None:
        """Refresh the list for *value*; hide it when there is no match.

        :param value: The current input value.
        :param catalogue: The merged catalogue, or ``None`` if not loaded.
        :param capabilities: The TUI's capabilities.
        """
        self.clear_options()
        matches = self.matches(value, catalogue, capabilities)
        if not matches:
            self.display = False
            return
        self.add_options([Option(self._label(c), id=c.name) for c in matches])
        self.display = True
