#!/usr/bin/env python3
"""
Standalone preview harness for the HITL panels.

Mounts a real HITL panel (the permission ask by default; select another with
``--panel``) directly on the Screen -- the same parent the app mounts it on --
so the panel's internal layout can be measured and tweaked:

* the scrolling ``.hitl-text`` region (``#perm-text``),
* the pinned ``.hitl-footer`` row, and
* the ``.actions`` button row inside it.

Run interactively (``--dev`` hot reloads the stylesheet on save)::

    textual run --dev utils_pkg/tests/ui/tui/preview_permission_panel.py

Run headless and print the measurements::

    python utils_pkg/tests/ui/tui/preview_permission_panel.py --measure

Select another HITL panel with ``--panel`` (the permission panel is the
default, and ``--help`` lists the choices)::

    python utils_pkg/tests/ui/tui/preview_permission_panel.py --measure --panel review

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
from typing import Any, cast

from klea_utils.ui.tui.components.hitl import (
    HitlDecisionPanel,
    HitlPanel,
    PermissionPanel,
)
from klea_utils.ui.tui.components.state_edit import StateEditPanel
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

#: A fake multi-section review ask; the section bodies are long enough that the
#: text region overflows at 80x24, so scrollability is observable.
FAKE_REVIEW_ASK: dict[str, Any] = {
    "kind": "review",
    "headline": "Review the plan before the run continues",
    "question": "Continue with this plan, revise it with feedback, or cancel?",
    "sections": [
        {
            "title": f"Step {index}",
            "body": (
                f"Step {index} reads the module, updates its call sites and runs "
                "the focused tests before reporting back. " * 4
            ).strip(),
        }
        for index in (1, 2, 3)
    ],
}

#: A fake multi-question input ask, with long question text per field.
FAKE_INPUT_ASK: dict[str, Any] = {
    "kind": "input",
    "questions": [
        {
            "question": (
                f"Question {index}: which behaviour should the run take here, "
                "and why? " * 3
            ).strip()
        }
        for index in (1, 2, 3)
    ],
}

#: A fake state-edit ask: a several-entry path list plus one text field.
FAKE_STATE_EDIT_ASK: dict[str, Any] = {
    "title": "Edit session settings",
    "description": "Adjust the session values before the run continues.",
    "fields": [
        {
            "key": "paths",
            "label": "Extra paths",
            "kind": "path_list",
            "value": [f"/tmp/extra/path-{index}/notes.txt" for index in range(1, 9)],
            "help": "Paths added to the session's allow list.",
        },
        {
            "key": "note",
            "label": "Session note",
            "kind": "text",
            "value": "A note carried through the rest of the session.",
            "help": "Free-form text stored on the session.",
        },
    ],
}

#: The previewable panels: name -> (panel class, representative payload, and
#: the panel's own field widget selector, ``""`` when it has none).
PANELS: dict[str, tuple[type[HitlDecisionPanel], dict[str, Any], str]] = {
    "permission": (PermissionPanel, FAKE_ASK, ""),
    "review": (HitlPanel, FAKE_REVIEW_ASK, "#hitl-feedback"),
    "input": (HitlPanel, FAKE_INPUT_ASK, "#hitl-answer-0"),
    "state-edit": (StateEditPanel, FAKE_STATE_EDIT_ASK, "#state-save"),
}

#: The panel previewed by default, so a no-arg run is unchanged.
DEFAULT_PANEL = "permission"


def _panel_spec(name: str) -> tuple[type[HitlDecisionPanel], dict[str, Any], str]:
    """Return the :data:`PANELS` entry for *name*, exiting on an unknown name.

    :param name: One of the :data:`PANELS` keys.
    :returns: The panel class, its payload, and its field widget selector.
    """
    try:
        return PANELS[name]
    except KeyError:
        choices = ", ".join(sorted(PANELS))
        raise SystemExit(f"unknown panel {name!r}; choose from: {choices}") from None


class PreviewApp(App[None]):
    """A minimal app hosting one HITL panel, as the real app does."""

    CSS_PATH = "preview_permission_panel.tcss"

    def __init__(self, panel_name: str = DEFAULT_PANEL) -> None:
        """Build the app for *panel_name* (the permission panel by default).

        :param panel_name: One of the :data:`PANELS` keys.
        """
        super().__init__()
        _panel_spec(panel_name)
        self.panel_name = panel_name

    def compose(self) -> ComposeResult:
        """Mount the selected panel directly on the Screen (no wrapper)."""
        panel_class, ask, _ = _panel_spec(self.panel_name)
        yield cast(Any, panel_class)(ask)


#: Module level so ``textual run`` can find it.
app = PreviewApp()


def _panel_from_argv(argv: list[str]) -> str:
    """Return the ``--panel`` value in *argv* (the default when absent).

    :param argv: The process arguments (``sys.argv``).
    :returns: One of the :data:`PANELS` keys.
    """
    for index, arg in enumerate(argv):
        if arg == "--panel" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--panel="):
            return arg.split("=", 1)[1]
    return DEFAULT_PANEL


async def _measure(panel_name: str = DEFAULT_PANEL) -> None:
    """Print the layout numbers of *panel_name* for two terminal sizes.

    :param panel_name: One of the :data:`PANELS` keys.
    """
    panel_class, _, field_selector = _panel_spec(panel_name)
    for width, height in ((80, 24), (120, 40)):
        # A fresh app per size: a single App instance cannot be driven through
        # run_test() twice (the second session times out waiting for screen).
        preview = PreviewApp(panel_name)
        async with preview.run_test(size=(width, height)) as pilot:
            await pilot.pause()
            panel = preview.screen.query_one(panel_class)
            text = panel.query_one(".hitl-text")
            footer = panel.query_one(".hitl-footer")
            actions = footer.query_one(".actions")
            print(f"--- size {width}x{height} ---")
            print(f"panel.region         = {panel.region}")
            print(f"panel.content_region = {panel.content_region}")
            print(f"text.region          = {text.region}")
            print(f"text.virtual_size    = {text.virtual_size}")
            print(f"text.max_scroll_y    = {text.max_scroll_y}")
            print(f"footer.region        = {footer.region}")
            print(f"actions.region       = {actions.region}")
            if field_selector:
                print(
                    f"field.region         = {panel.query_one(field_selector).region}"
                )
            slack_after = panel.content_region.bottom - footer.region.bottom
            print(f"slack after footer   = {slack_after}")
            inside = text.region.height - text.virtual_size.height
            print(f"slack inside text    = {inside}")
            print()


def _print_usage() -> None:
    """Print the harness usage and the selectable panel names."""
    choices = ", ".join(sorted(PANELS))
    print(
        "usage: preview_permission_panel.py [--measure] [--panel NAME]\n\n"
        f"panels: {choices}\n"
        f"default panel: {DEFAULT_PANEL}"
    )


if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        _print_usage()
        raise SystemExit(0)
    requested = _panel_from_argv(sys.argv)
    if "--measure" in sys.argv:
        asyncio.run(_measure(requested))
    elif requested == DEFAULT_PANEL:
        app.run()
    else:
        PreviewApp(requested).run()
