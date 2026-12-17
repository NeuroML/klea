#!/usr/bin/env python3
"""
Header component: title bar, dark-mode toggle and exit button.

File: klea_utils/ui/web/nicegui/components/header.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import logging
import os
from pathlib import Path

from nicegui import app, background_tasks, ui

from klea_utils.ui.exit_confirm import EXIT_CONFIRM_MESSAGE, EXIT_CONFIRM_TITLE
from klea_utils.ui.web.nicegui.components.context import PageContext, is_shared_mode
from klea_utils.ui.web.nicegui.components.stream import stop_all_streams

logger = logging.getLogger(__name__)

#: Delay before shutting the server down, so the fire-and-forget
#: ``window.close()`` has a chance to reach the browser first.
_TAB_CLOSE_GRACE_SECONDS = 0.2

#: Environment variable naming the header logo image file.
LOGO_ENV_VAR = "KLEA_WEB_LOGO"

#: URL path the header logo is served from (a single file, never a directory).
_LOGO_URL_PATH = "/_klea/logo"

#: Image suffixes a browser can render for the header logo.
_SUPPORTED_LOGO_SUFFIXES = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".webp",
        ".ico",
        ".bmp",
        ".avif",
    }
)

#: Cached URL returned by ``app.add_static_file`` for the header logo, or
#: ``None`` when no logo is configured.
_LOGO_URL: str | None = None

#: Whether the logo has been resolved already, so the route is registered once.
_LOGO_RESOLVED = False


def resolve_logo_url() -> str | None:
    """Return the served URL of the header logo named by ``KLEA_WEB_LOGO``.

    Registers the logo file once with NiceGUI's ``app.add_static_file`` route
    (a single file, so no directory is exposed) and caches the returned URL.
    The environment variable is read once per process.  Returns ``None`` when
    no logo is configured, or when the configured path or suffix is unusable --
    a warning is logged rather than aborting startup.
    """
    global _LOGO_URL, _LOGO_RESOLVED
    if _LOGO_RESOLVED:
        return _LOGO_URL

    _LOGO_RESOLVED = True
    raw = os.environ.get(LOGO_ENV_VAR, "").strip()
    if not raw:
        return None

    path = Path(raw).expanduser().resolve()
    if not path.is_file():
        logger.warning("header logo file not found: %s", raw)
        return None
    if path.suffix.lower() not in _SUPPORTED_LOGO_SUFFIXES:
        logger.warning("unsupported header logo file type: %s", raw)
        return None
    try:
        _LOGO_URL = app.add_static_file(
            local_file=path,
            url_path=_LOGO_URL_PATH,
            single_use=False,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("could not register header logo %s: %s", raw, e)
        _LOGO_URL = None
    return _LOGO_URL


def attach_header(ctx: PageContext) -> None:
    """Build the page header: title, subtitle, dark-mode toggle, exit button.

    Relies on ``ctx.dark`` being set by :func:`theme.install_theme`
    before this is called.  Registers ``ctx.exit_app``: it stops this page's
    active runs, then shuts the NiceGUI server down (which, for a
    client-spawned server, ends the subprocess via the CLI's process-group
    teardown).  ``ctx.exit_app`` is the immediate action used by the ``/exit``
    client command; the header's exit button confirms first, since an
    accidental click would stop the server for every open tab.

    :param ctx: The shared page context.
    """

    def _exit_app():
        """Stop the page's runs, close the tab, then shut the server down."""
        logger.info("exit requested from the web header")
        stop_all_streams(ctx)
        _close_browser_tab()
        # Give the fire-and-forget ``window.close()`` a moment to reach the
        # browser before the socket drops, then stop the server.
        background_tasks.create(_shutdown_soon())

    def _close_browser_tab() -> None:
        """Best-effort ``window.close()``.

        Browsers only let a script close a window it opened itself, so this is
        a no-op for a normal, user-opened tab; the server is stopped either way.
        """
        try:
            ui.run_javascript("window.close()")
        except Exception as e:  # noqa: BLE001
            logger.debug("window.close() not sent: %s", e)

    async def _shutdown_soon() -> None:
        await asyncio.sleep(_TAB_CLOSE_GRACE_SECONDS)
        app.shutdown()

    def _confirm_exit() -> None:
        """Confirm before exiting: the header button is easy to hit by accident.

        The dialog always shows (an accidental click would stop the web server
        for every open tab, not just this one); ``/exit`` skips it because
        typing the command is deliberate.
        """
        logger.debug("opening exit-confirmation dialog")
        dialog = ui.dialog()
        with dialog, ui.card():
            ui.label(EXIT_CONFIRM_TITLE).classes("text-lg font-bold")
            ui.label(EXIT_CONFIRM_MESSAGE).classes("text-sm")
            with ui.row().classes("w-full justify-end"):
                ui.button("Cancel", on_click=dialog.close)
                ui.button("Exit", on_click=lambda: (dialog.close(), _exit_app())).props(
                    "unelevated color=negative"
                )
        dialog.open()

    if is_shared_mode():
        ctx.exit_app = None
    else:
        ctx.exit_app = _exit_app

    # Register the configured header logo once and keep its served URL at hand
    # for the header row below (``None`` when no logo is configured).
    logo_url = resolve_logo_url()
    if logo_url:
        logger.debug("header logo served from %s", logo_url)

    with ui.header().classes("klea-header items-center"):
        if logo_url:
            ui.image(logo_url).classes("h-8 w-auto shrink-0 mr-2 object-contain").props(
                'fit=contain alt="Application logo"'
            )
        ui.label(ctx.title).classes("text-xl font-bold")
        if ctx.subtitle:
            # Inherit the header's themed foreground (``--klea-header-fg``,
            # default white) and set it apart by opacity rather than a fixed
            # Quasar grey, so a custom theme's header text colour applies.
            ui.label(ctx.subtitle).classes("text-sm opacity-80 ml-2 mr-2")
        ui.space()

        def _toggle_dark():
            """Toggle between explicit dark and light modes.

            From auto mode (``None``, following the system preference) the
            first click pins explicit dark mode (``True``); subsequent clicks
            flip between ``True`` and ``False``.  ``DarkMode.toggle()`` is not
            used because it raises a ``ValueError`` when the value is ``None``.
            """
            ctx.dark.value = True if ctx.dark.value is None else not ctx.dark.value
            logger.debug("toggled dark mode: value=%s", ctx.dark.value)

        # ``color=None`` leaves the icon colour unset so the buttons inherit
        # the header's themed foreground instead of a fixed white/primary.
        ui.button(icon="dark_mode", on_click=_toggle_dark, color=None).props(
            "flat round"
        )
        if not is_shared_mode():
            ui.button(
                icon="power_settings_new", on_click=_confirm_exit, color=None
            ).props("flat round").tooltip("Exit")
