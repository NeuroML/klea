#!/usr/bin/env python3
"""
Query input widget for the Klea TUI.

The chat panel's query entry: a multi-line, soft-wrapping text area that grows
with its content up to a capped height (then scrolls), mirroring the web
client's autogrowing textarea.  The entry sits at the bottom of a themed frame
(so the cursor is on the bottom line and the box grows upward, like the web
composer).  Enter submits the query; Ctrl+J (Textual's ``newline`` key) or
Shift+Enter inserts a newline, so a pasted multi-line block can be edited
before sending.  Ctrl+J is the portable choice: it is a distinct key
(``\\x0a``) sent by every terminal, whereas Shift+Enter is only distinguishable
on terminals that implement the extended (Kitty) keyboard protocol.

File: klea_utils/ui/tui/components/input.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging

from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import TextArea

logger = logging.getLogger(__name__)


class QueryInput(Vertical):
    """The query composer: a themed, padded frame around the entry.

    The frame has one row of vertical padding and the entry starts at a single
    row, growing with the text (then scrolling at ``max-height``); this makes a
    compact box that expands as needed.  The background lives on the frame
    (``$primary 15%``, theme-aware, matching the user transcript blocks) rather
    than as a border, so the whole padded area reads as the input surface.
    """

    DEFAULT_CSS = """
    QueryInput {
        height: auto;
        padding: 1 0;
        background: $primary 15%;
        margin-bottom: 1;
    }
    QueryInput QueryTextArea {
        height: auto;
        /* The entry grows with the text and starts scrolling past this many
         * rows; the frame (auto height) just wraps it plus the padding. */
        max-height: 8;
        border: none;
        background: transparent;
    }
    QueryInput QueryTextArea:focus {
        border: none;
    }
    """

    def compose(self) -> ComposeResult:
        """Compose the bottom-aligned query entry."""
        yield QueryTextArea(id="query-input")


class QueryTextArea(TextArea):
    """Multi-line, autogrowing query entry.

    Soft-wraps and grows with its text up to ``max-height`` (then scrolls).
    Enter submits; Ctrl+J (or Shift+Enter on a supporting terminal) inserts a
    newline.
    """

    #: Keys that insert a newline.  ``ctrl+j`` is Textual's ``newline`` alias
    #: and a distinct byte every terminal sends; ``shift+enter`` needs the
    #: extended keyboard protocol, so it cannot replace it.
    _NEWLINE_KEYS = frozenset({"ctrl+j", "newline", "shift+enter"})

    class Submitted(Message):
        """Posted when the user presses Enter to submit the query."""

        def __init__(self, value: str) -> None:
            """Store the submitted text.

            :param value: The current text of the text area.
            """
            super().__init__()
            self.value = value

    def __init__(
        self,
        *,
        id: str | None = None,
        submit_on_enter: bool = True,
        placeholder: str = "Type a query or /command, then Enter...",
    ) -> None:
        """Build the query entry.

        :param id: Optional DOM id for the widget.
        :param submit_on_enter: Whether Enter submits the entry.  With
            ``False`` Enter inserts a newline instead, so an ask panel that owns
            its own submit button never posts a query by accident.
        :param placeholder: The placeholder shown while the entry is empty.
        """
        super().__init__(
            soft_wrap=True,
            placeholder=placeholder,
            id=id,
        )
        self.submit_on_enter = submit_on_enter

    async def _on_key(self, event: events.Key) -> None:
        """Route Enter to submit and a newline key to insert.

        :param event: The key event.
        """
        if event.key == "enter" and self.submit_on_enter:
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.text))
            return
        if event.key in self._NEWLINE_KEYS:
            # TextArea only maps a bare "enter" to a newline; insert it here
            # for Ctrl+J / Shift+Enter so a multi-line entry stays editable.
            event.stop()
            event.prevent_default()
            self.insert("\n")
            return
        if event.key == "tab" and self._complete_command():
            # The completion was consumed, so Tab must not also move focus.
            event.stop()
            event.prevent_default()
            return
        await super()._on_key(event)

    def _complete_command(self) -> bool:
        """Complete a bare ``/prefix`` in the composer to its full command.

        Only the main query composer completes: the HITL feedback field (and
        any other text area) keeps Tab for focus navigation, as do plain text
        and an input that already holds a space.

        :returns: ``True`` when the text was completed, so Tab is consumed.
        """
        if not self.submit_on_enter or self.id != "query-input":
            return False
        value = self.text.strip()
        if not value.startswith("/") or " " in value:
            return False
        # Lazy import: keeps the components' import graph acyclic.
        from klea_utils.ui.tui.components.commands import (
            TUI_CAPABILITIES,
            CommandSuggestions,
        )

        matches = CommandSuggestions.matches(
            value, getattr(self.app, "catalogue", None), TUI_CAPABILITIES
        )
        if not matches:
            return False
        self.text = f"/{matches[0].name} "
        # Assigning the text resets the caret to the start of the buffer; move
        # it to the end so the user keeps typing after the completed command.
        self.cursor_position = len(self.text)
        logger.debug("Completed %r to /%s", value, matches[0].name)
        return True
