#!/usr/bin/env python3
"""
Standalone preview harness for the HITL permission panel.

Mounts a real :class:`~klea_utils.ui.tui.components.hitl.PermissionPanel`
directly on the Screen -- the same parent the app mounts it on -- so the
panel's internal layout can be measured and tweaked:

* the scrolling ``.hitl-text`` region (``#perm-text``),
* the pinned ``.hitl-footer`` row, and
* the ``.actions`` button row inside it.

Run interactively (``--dev`` hot reloads the stylesheet on save)::

    textual run --dev utils_pkg/tests/ui/tui/preview_permission_panel.py

Run headless and print the measurements::

    python utils_pkg/tests/ui/tui/preview_permission_panel.py --measure

The numbers answer the layout question directly:

* slack INSIDE the text region when ``text.region.height`` exceeds
  ``text.virtual_size.height`` (or ``text.max_scroll_y > 0``);
* slack AFTER the footer when
  ``panel.content_region.bottom - footer.region.bottom > 0``.

File: utils_pkg/tests/ui/tui/preview_permission_panel.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from klea_utils.ui.tui.components.hitl import PermissionPanel
from textual.app import App, ComposeResult

#: A fake permission ask carrying only the keys ``PermissionPanel`` reads
#: (``question`` and ``requests``); each request supplies the path, the
#: tool-call context and token offsets so the highlighted-token branch runs.
FAKE_ASK: dict[str, Any] = {
    "kind": "permission",
    "question": "Allow access to these paths for this turn?",
    "requests": [
        {
            "kind": "outside",
            "path": "/tmp/outside-project/notes.txt",
            "tool": "write_file",
            "argument": "path",
            "confidence": "high",
            "argument_preview": "/tmp/outside-project/notes.txt",
            "raw": "/tmp/outside-project/notes.txt",
            "raw_preview": "/tmp/outside-project/notes.txt",
            "source": "value:path",
            "preview_token_start": 0,
            "preview_token_end": 30,
        },
        {
            "kind": "sensitive",
            "path": "~/.ssh/id_ed25519",
            "tool": "read_file",
            "argument": "path",
            "confidence": "medium",
            "argument_preview": "~/.ssh/id_ed25519",
            "raw": "~/.ssh/id_ed25519",
            "raw_preview": "~/.ssh/id_ed25519",
            "source": "value:path",
        },
    ],
}


class PreviewApp(App[None]):
    """A minimal app hosting one PermissionPanel, as the real app does."""

    CSS_PATH = "preview_permission_panel.tcss"

    def compose(self) -> ComposeResult:
        """Mount the panel directly on the Screen (no wrapper container)."""
        yield PermissionPanel(FAKE_ASK)


#: Module level so ``textual run`` can find it.
app = PreviewApp()


async def _measure() -> None:
    """Print the panel layout numbers for two terminal sizes."""
    for width, height in ((80, 24), (120, 40)):
        # A fresh app per size: a single App instance cannot be driven through
        # run_test() twice (the second session times out waiting for screen).
        preview = PreviewApp()
        async with preview.run_test(size=(width, height)) as pilot:
            await pilot.pause()
            panel = preview.screen.query_one(PermissionPanel)
            text = panel.query_one("#perm-text")
            footer = panel.query_one(".hitl-footer")
            actions = panel.query_one(".actions")
            print(f"--- size {width}x{height} ---")
            print(f"panel.region         = {panel.region}")
            print(f"panel.content_region = {panel.content_region}")
            print(f"text.region          = {text.region}")
            print(f"text.virtual_size    = {text.virtual_size}")
            print(f"text.max_scroll_y    = {text.max_scroll_y}")
            print(f"footer.region        = {footer.region}")
            print(f"actions.region       = {actions.region}")
            slack_after = panel.content_region.bottom - footer.region.bottom
            print(f"slack after footer   = {slack_after}")
            inside = text.region.height - text.virtual_size.height
            print(f"slack inside text    = {inside}")
            print()


if __name__ == "__main__":
    if "--measure" in sys.argv:
        asyncio.run(_measure())
    else:
        app.run()
