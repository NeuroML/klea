#!/usr/bin/env python3
"""
Tests for the shared NiceGUI components.

The components are rendered on a minimal in-process page (see
``conftest.py``) and driven with NiceGUI's user simulation, so the
assertions cover what a user actually sees (header, footer, chat
empty-state, session list), not just the underlying state helpers.

File: tests/ui/web/test_web_ui.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from klea_utils.ui.web.nicegui.components import header
from klea_utils.ui.web.nicegui.components.chat_list import _chat_preview
from klea_utils.ui.web.nicegui.components.context import (
    SHARED_ENV_VAR,
    is_shared_mode,
)
from nicegui import ui
from nicegui.testing.user_interaction import UserInteraction


def _json_body(request) -> dict:
    """Parse a recorded request JSON body, returning {} when invalid."""
    import json

    try:
        body = json.loads(request.content or b"{}")
    except Exception:  # noqa: BLE001
        return {}
    return body if isinstance(body, dict) else {}


def _buttons_with(user, predicate) -> list:
    return [button for button in user.find(ui.button).elements if predicate(button)]


def _power_button(user) -> list:
    return _buttons_with(
        user, lambda b: "power_settings_new" in str(getattr(b, "_props", ""))
    )


def _exit_button(user) -> list:
    return _buttons_with(user, lambda b: getattr(b, "text", "") == "Exit")


async def _wait_for(predicate, retries: int = 50, delay: float = 0.05) -> bool:
    """Poll *predicate* until it is true (or give up after *retries*)."""
    import asyncio

    for _ in range(retries):
        if predicate():
            return True
        await asyncio.sleep(delay)
    return False


def _stub_exit_hooks(monkeypatch) -> list[int]:
    """Replace the exit side effects (browser close + server shutdown)."""
    shutdown_calls: list[int] = []
    monkeypatch.setattr(header, "stop_all_streams", lambda ctx: None)
    monkeypatch.setattr(header.ui, "run_javascript", lambda *a, **k: None)
    monkeypatch.setattr(header.app, "shutdown", lambda: shutdown_calls.append(1))
    return shutdown_calls


async def test_page_renders_chrome(utils_user):
    """The header title, chat empty-state and center tabs render."""
    await utils_user.open("/")
    await utils_user.should_see("Klea Test")
    await utils_user.should_see("Start a conversation")
    await utils_user.should_see("inspect")


def _capture_page_context(monkeypatch, *, chat_id: str = ""):
    """Capture the PageContext built by the page fixture and pin its chat."""
    from klea_utils.ui.web.nicegui.components import context as context_module

    captured: list = []
    original = context_module.PageContext

    class _CapturedPageContext(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if chat_id:
                self.chat_id = chat_id
            if not getattr(self, "client_id", ""):
                from klea_utils.ui.client import new_client_id

                self.client_id = new_client_id()
            captured.append(self)

    monkeypatch.setattr(context_module, "PageContext", _CapturedPageContext)
    return captured


def _presence_put_requests(fake_backend, chat_id: str) -> list:
    """Return recorded presence PUT requests for *chat_id*."""
    requests = []
    for request in fake_backend.requests:
        if request.method != "PUT" or request.url.path != "/chat/u/presence":
            continue
        body = _json_body(request)
        if body.get("chat_id") == chat_id:
            requests.append(request)
    return requests


def _descendant_elements(element) -> list:
    """Return all descendants of *element* (NiceGUI version tolerant)."""
    walker = getattr(element, "descendants", None)
    if callable(walker):
        return list(walker())
    slot = getattr(element, "default_slot", None)
    found = []
    for child in list(getattr(slot, "children", []) or []):
        found.append(child)
        found.extend(_descendant_elements(child))
    return found


def _node_texts(element) -> list[str]:
    """Return non-empty element texts for *element* and its descendants."""
    texts = []
    for node in [element, *_descendant_elements(element)]:
        text = getattr(node, "text", None)
        if text:
            texts.append(str(text))
    return texts


def _chat_item(user, title: str):
    """Return the chat-list ``ui.item`` row whose label is *title*."""
    from nicegui import ui

    for item in user.find(ui.item).elements:
        if any(title in text for text in _node_texts(item)):
            return item
    raise AssertionError(f"chat item for {title!r} not found")


async def test_chat_list_marks_open_elsewhere_with_devices_indicator(
    fake_backend, utils_user
):
    """A chat open elsewhere shows the devices icon and its tooltip note."""
    from datetime import datetime

    created = 1700000000.0
    fake_backend.chats = [
        {
            "chat_id": "shared1",
            "title": "Shared Chat",
            "created_at": created,
            "preview": "hello",
            "active": False,
            "open_elsewhere": True,
        }
    ]

    await utils_user.open("/")
    await utils_user.should_see("Shared Chat", retries=50)

    stamp = datetime.fromtimestamp(created).astimezone().strftime("%a %d %b %Y at %X")
    expected_tooltip = f"Created: {stamp} - open in another session"
    labels = [
        str(getattr(label, "text", "") or "")
        for label in utils_user.find(ui.label).elements
    ]
    assert expected_tooltip in labels

    devices_icons = [
        icon
        for icon in utils_user.find(ui.icon).elements
        if getattr(icon, "name", "") == "devices"
        or "devices" in str(getattr(icon, "_props", ""))
    ]
    assert devices_icons
    assert any("text-warning" in _class_names(icon) for icon in devices_icons)


async def test_presence_put_uses_stable_client_id_on_load_and_switch(
    fake_backend, utils_user
):
    """Initial load and switching register presence with one stable client id."""
    import json

    fake_backend.initial_chat_id = "c1"
    fake_backend.chats = [
        {
            "chat_id": "c1",
            "title": "First Chat",
            "created_at": 1700000000.0,
            "preview": "",
            "active": False,
        },
        {
            "chat_id": "c2",
            "title": "Second Chat",
            "created_at": 1700000100.0,
            "preview": "",
            "active": False,
        },
    ]

    await utils_user.open("/")
    assert await _wait_for(
        lambda: bool(_presence_put_requests(fake_backend, "c1")), retries=100
    )
    await utils_user.should_see("First Chat", retries=50)
    ctx = fake_backend.contexts[-1]
    assert ctx.chat_id == "c1"

    ctx.switch_chat("c2")
    assert await _wait_for(
        lambda: bool(_presence_put_requests(fake_backend, "c2")), retries=100
    )

    presence_requests = [
        request
        for request in fake_backend.requests
        if request.method == "PUT" and request.url.path == "/chat/u/presence"
    ]
    assert [
        json.loads(request.content)["chat_id"] for request in presence_requests
    ] == ["c1", "c2"]
    client_ids = [
        request.headers.get("X-Klea-Client-Id") for request in presence_requests
    ]
    assert all(client_ids)
    assert len(set(client_ids)) == 1
    assert client_ids[0] == ctx.client_id


async def test_delete_refusal_keeps_chat_and_active_session(
    fake_backend, utils_user, monkeypatch
):
    """A 409 delete refusal notifies and leaves local state untouched."""
    import asyncio

    from klea_utils.ui.state import chats
    from klea_utils.ui.web.nicegui.components import chat_list

    fake_backend.initial_chat_id = "c1"
    fake_backend.chats = [
        {
            "chat_id": "c1",
            "title": "First Chat",
            "created_at": 1700000000.0,
            "preview": "",
            "active": False,
            "open_elsewhere": True,
        },
        {
            "chat_id": "c2",
            "title": "Second Chat",
            "created_at": 1700000100.0,
            "preview": "",
            "active": False,
        },
    ]
    fake_backend.delete_status = 409
    notifications: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        chat_list.ui,
        "notify",
        lambda message, **kwargs: notifications.append((str(message), kwargs)),
    )

    await utils_user.open("/")
    await utils_user.should_see("First Chat", retries=50)
    ctx = fake_backend.contexts[-1]
    assert ctx.chat_id == "c1"

    item = _chat_item(utils_user, "First Chat")
    menu_buttons = [
        node
        for node in _descendant_elements(item)
        if isinstance(node, ui.button)
        and "more_vert" in str(getattr(node, "_props", ""))
    ]
    assert menu_buttons
    UserInteraction(utils_user, {menu_buttons[0]}, None).click()
    await asyncio.sleep(0.1)
    delete_items = [
        node
        for node in _descendant_elements(item)
        if isinstance(node, ui.menu_item) and "Delete" in _node_texts(node)
    ]
    assert delete_items
    UserInteraction(utils_user, {delete_items[0]}, None).click()
    await utils_user.should_see("Delete session?", retries=50)

    delete_buttons = _buttons_with(
        utils_user, lambda button: getattr(button, "text", "") == "Delete"
    )
    assert delete_buttons
    UserInteraction(utils_user, {delete_buttons[0]}, None).click()

    assert await _wait_for(
        lambda: any(
            request.method == "DELETE" and request.url.path == "/chat/u/c1"
            for request in fake_backend.requests
        ),
        retries=100,
    )
    assert await _wait_for(
        lambda: any(
            "open in another session" in message for message, _ in notifications
        ),
        retries=100,
    )

    message, kwargs = next(
        (note for note in notifications if "open in another session" in note[0]),
        notifications[-1],
    )
    assert "open in another session" in message
    assert kwargs.get("type") == "warning"
    assert "u:c1" in chats
    assert ctx.chat_id == "c1"
    await utils_user.should_see("First Chat", retries=50)


def _slot_children(element) -> list:
    slot = getattr(element, "default_slot", None)
    children = getattr(slot, "children", None)
    return list(children) if children is not None else []


def _class_names(element) -> set:
    classes = getattr(element, "_classes", None)
    if classes is None:
        attr = getattr(element, "classes", "")
        classes = attr() if callable(attr) else attr
    if isinstance(classes, (list, tuple, set)):
        return {str(name) for name in classes}
    return set(str(classes).split())


def _image_source(image) -> str:
    props = getattr(image, "_props", None) or {}
    if isinstance(props, dict):
        for key in ("src", "source"):
            value = props.get(key)
            if value:
                return str(value)
    for attr in ("source", "_source"):
        value = getattr(image, attr, None)
        if value:
            return str(value)
    return ""


def _reset_logo_cache(monkeypatch) -> None:
    """Force the header logo resolver to re-read ``KLEA_WEB_LOGO``."""
    monkeypatch.setattr(header, "_LOGO_RESOLVED", False)
    monkeypatch.setattr(header, "_LOGO_URL", None)


async def test_header_renders_logo_left_of_title(utils_user, monkeypatch, tmp_path):
    """A configured logo renders one image immediately left of the title."""
    logo_file = tmp_path / "logo.png"
    logo_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    registered: list = []

    def fake_add_static_file(**kwargs):
        registered.append(kwargs)
        return "/_klea/logo"

    monkeypatch.setenv(header.LOGO_ENV_VAR, str(logo_file))
    monkeypatch.setattr(header.app, "add_static_file", fake_add_static_file)
    _reset_logo_cache(monkeypatch)

    await utils_user.open("/")

    images = list(utils_user.find(ui.image).elements)
    assert len(images) == 1
    image = images[0]
    assert _image_source(image) == "/_klea/logo"
    assert {"h-8", "w-auto", "shrink-0", "mr-2"} <= _class_names(image)
    props = getattr(image, "_props", None) or {}
    assert isinstance(props, dict)
    assert props.get("alt") == "Application logo"
    assert registered
    assert registered[0]["url_path"] == "/_klea/logo"
    assert str(registered[0]["local_file"]) == str(logo_file.resolve())

    headers = list(utils_user.find(ui.header).elements)
    assert len(headers) == 1
    children = _slot_children(headers[0])
    assert image in children
    title_index = next(
        index
        for index, child in enumerate(children)
        if isinstance(child, ui.label)
        and str(getattr(child, "text", "")) == "Klea Test"
    )
    assert children.index(image) + 1 == title_index


async def test_header_without_logo_has_no_image(utils_user, monkeypatch):
    """Without a configured logo the header carries no image."""
    monkeypatch.delenv(header.LOGO_ENV_VAR, raising=False)
    monkeypatch.setattr(
        header.app,
        "add_static_file",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("unexpected logo")),
    )
    _reset_logo_cache(monkeypatch)

    await utils_user.open("/")

    headers = list(utils_user.find(ui.header).elements)
    assert len(headers) == 1
    children = _slot_children(headers[0])
    assert children
    assert not [child for child in children if isinstance(child, ui.image)]
    assert isinstance(children[0], ui.label)
    assert str(getattr(children[0], "text", "")) == "Klea Test"


def test_resolve_logo_url_registers_static_file_once(monkeypatch, tmp_path):
    """The resolver registers the logo once and caches the served URL."""
    logo_file = tmp_path / "logo.png"
    logo_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    calls: list = []

    def fake_add_static_file(**kwargs):
        calls.append(kwargs)
        return "/_klea/logo"

    monkeypatch.setenv(header.LOGO_ENV_VAR, str(logo_file))
    monkeypatch.setattr(header.app, "add_static_file", fake_add_static_file)
    _reset_logo_cache(monkeypatch)

    assert header.resolve_logo_url() == "/_klea/logo"
    assert len(calls) == 1
    assert str(calls[0]["local_file"]) == str(logo_file.resolve())
    assert calls[0]["url_path"] == "/_klea/logo"

    assert header.resolve_logo_url() == "/_klea/logo"
    assert len(calls) == 1


def test_resolve_logo_url_unset_is_noop(monkeypatch):
    """With no KLEA_WEB_LOGO the resolver returns None and registers nothing."""
    calls: list = []
    monkeypatch.delenv(header.LOGO_ENV_VAR, raising=False)
    monkeypatch.setattr(
        header.app, "add_static_file", lambda **kwargs: calls.append(kwargs)
    )
    _reset_logo_cache(monkeypatch)

    assert header.resolve_logo_url() is None
    assert calls == []


async def test_header_has_an_exit_button(utils_user):
    """The header offers an exit button (the ``/exit`` affordance)."""
    await utils_user.open("/")
    assert _power_button(utils_user)


def test_is_shared_mode_reads_env(monkeypatch):
    """Shared mode is on only when KLEA_WEB_SHARED is ``1``."""
    monkeypatch.delenv(SHARED_ENV_VAR, raising=False)
    assert is_shared_mode() is False
    monkeypatch.setenv(SHARED_ENV_VAR, "1")
    assert is_shared_mode() is True
    monkeypatch.setenv(SHARED_ENV_VAR, "0")
    assert is_shared_mode() is False


async def test_shared_page_hides_exit_and_has_no_exit_hook(utils_user, monkeypatch):
    """Shared mode hides the exit button and registers no exit hook."""
    monkeypatch.setenv(SHARED_ENV_VAR, "1")
    captured: list = []
    original = header.attach_header

    def _capture(ctx):
        original(ctx)
        captured.append(ctx)

    monkeypatch.setattr(header, "attach_header", _capture)

    await utils_user.open("/")

    assert not _power_button(utils_user)
    assert captured
    assert captured[0].exit_app is None


async def test_exit_button_confirms_before_exiting(utils_user, monkeypatch):
    """The header exit button asks first; only Exit stops the server."""
    shutdown_calls = _stub_exit_hooks(monkeypatch)

    await utils_user.open("/")
    power = _power_button(utils_user)
    assert power
    UserInteraction(utils_user, {power[0]}, None).click()

    await utils_user.should_see("Exit Klea?", retries=50)
    assert shutdown_calls == []

    exit_buttons = _exit_button(utils_user)
    assert exit_buttons
    UserInteraction(utils_user, {exit_buttons[0]}, None).click()

    assert await _wait_for(lambda: shutdown_calls == [1])


async def test_exit_dialog_cancel_keeps_the_server_running(utils_user, monkeypatch):
    """Cancelling the exit dialog does not shut the server down."""
    shutdown_calls = _stub_exit_hooks(monkeypatch)

    await utils_user.open("/")
    power = _power_button(utils_user)
    assert power
    UserInteraction(utils_user, {power[0]}, None).click()
    await utils_user.should_see("Exit Klea?", retries=50)

    cancel_buttons = _buttons_with(
        utils_user, lambda b: getattr(b, "text", "") == "Cancel"
    )
    assert cancel_buttons
    UserInteraction(utils_user, {cancel_buttons[0]}, None).click()

    assert shutdown_calls == []


async def test_header_dark_mode_defaults_to_auto_and_toggle_persists(utils_user):
    """A fresh session starts in auto; header clicks pin explicit modes."""
    from nicegui import app

    await utils_user.open("/")

    dark_modes = list(utils_user.find(ui.dark_mode).elements)
    assert len(dark_modes) == 1
    dark = dark_modes[0]
    assert dark.value is None
    assert app.storage.user.get("dark_mode") is None

    dark_buttons = _buttons_with(
        utils_user,
        lambda button: "dark_mode" in str(getattr(button, "_props", "")),
    )
    assert dark_buttons
    dark_button = dark_buttons[0]

    UserInteraction(utils_user, {dark_button}, None).click()
    assert await _wait_for(lambda: dark.value is True)
    assert await _wait_for(lambda: app.storage.user.get("dark_mode") is True)

    UserInteraction(utils_user, {dark_button}, None).click()
    assert await _wait_for(lambda: dark.value is False)
    assert await _wait_for(lambda: app.storage.user.get("dark_mode") is False)


def _capture_theme_css(monkeypatch) -> list[str]:
    """Record ``ui.add_css`` calls and reset the theme resolution cache."""
    from klea_utils.ui.web.nicegui.components import theme as theme_module

    added: list[str] = []
    monkeypatch.setattr(
        theme_module.ui, "add_css", lambda css, *a, **k: added.append(css)
    )
    monkeypatch.setattr(theme_module, "_THEME_RESOLVED", False)
    monkeypatch.setattr(theme_module, "_ACTIVE_THEME", None)
    monkeypatch.setattr(theme_module, "_INCLUDE_COLORS_CSS", False)
    return added


async def test_header_carries_themed_class_with_primary_defaults(
    utils_user, monkeypatch
):
    """The header carries ``.klea-header`` and falls back to the primary."""
    from klea_utils.web_theme import THEME_ENV_VAR

    added = _capture_theme_css(monkeypatch)
    monkeypatch.delenv(THEME_ENV_VAR, raising=False)

    await utils_user.open("/")

    headers = list(utils_user.find(ui.header).elements)
    assert len(headers) == 1
    assert "klea-header" in _class_names(headers[0])

    joined = "\n".join(added)
    # The base rule resolves the optional tokens with today's primary/white
    # defaults, so no theme tokens are emitted when none is configured.
    assert "var(--klea-header-bg, var(--q-primary))" in joined
    assert "var(--klea-header-fg, #ffffff)" in joined
    assert "--klea-header-bg:" not in joined
    assert "--klea-header-fg:" not in joined


async def test_header_applies_theme_configured_colours(
    utils_user, monkeypatch, tmp_path
):
    """A theme's header colours are emitted and applied to the header."""
    from klea_utils.web_theme import THEME_ENV_VAR

    theme_file = tmp_path / "theme.json"
    theme_file.write_text(
        '{"name": "HeaderTest", '
        '"light": {"--klea-header-bg": "#0b5fff", "--klea-header-fg": "#fefefe"}, '
        '"dark": {"--klea-header-bg": "#101010", "--klea-header-fg": "#f0f0f0"}}',
        encoding="utf-8",
    )
    added = _capture_theme_css(monkeypatch)
    monkeypatch.setenv(THEME_ENV_VAR, str(theme_file))

    await utils_user.open("/")

    joined = "\n".join(added)
    assert "--klea-header-bg: #0b5fff;" in joined
    assert "--klea-header-fg: #fefefe;" in joined
    assert "--klea-header-bg: #101010;" in joined
    assert "--klea-header-fg: #f0f0f0;" in joined

    headers = list(utils_user.find(ui.header).elements)
    assert len(headers) == 1
    assert "klea-header" in _class_names(headers[0])


async def test_hitl_input_form_separates_consecutive_question_sets(
    fake_backend, utils_user
):
    """A multi-question ask renders one .hitl-question-set per question.

    The ask only renders for the active chat (``render_turn_status`` reads the
    active chat's own state), so the test hydrates one chat, switches to it,
    and then inspects the mounted form: one ``.hitl-question-set`` wrapper per
    question, each holding its question label and exactly one answer field,
    in question order, while the action buttons stay pinned in the sibling
    ``.hitl-ask-footer`` column so a long prompt cannot scroll them out of
    view.  The separator is the adjacent-sibling ``border-top`` CSS rule on
    the wrappers, so no divider element is mounted.
    """
    from klea_utils.ui.state import ensure_chat

    fake_backend.chats = [{"chat_id": "c1", "title": "Ask Chat", "created_at": 0}]

    await utils_user.open("/")
    await utils_user.should_see("Ask Chat", retries=50)

    chat = ensure_chat("u", "c1")
    chat["turn_status"] = {"kind": "awaiting_input"}
    chat["interrupt"] = {
        "kind": "input",
        "interrupt_id": "i1",
        "questions": [
            {"question": "first question?"},
            {"question": "second question?"},
        ],
    }

    def _descendants(element) -> list:
        """Return *element*'s descendants (version tolerant)."""
        walker = getattr(element, "descendants", None)
        if callable(walker):
            return list(walker())
        slot = getattr(element, "default_slot", None)
        found = []
        for child in list(getattr(slot, "children", []) or []):
            found.append(child)
            found.extend(_descendants(child))
        return found

    def _classes(element) -> str:
        """Return a rendered element's CSS classes (version tolerant)."""
        classes = getattr(element, "_classes", None)
        if classes is None:
            attr = getattr(element, "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    def _texts(element) -> list:
        """Return the text of *element* and its descendants."""
        nodes = [element, *_descendants(element)]
        return [str(getattr(node, "text", "") or "") for node in nodes]

    # Selecting the chat sets ``ctx.chat_id`` and re-renders the transcript,
    # which mounts the pending ask from that chat's state.
    chat_items = [
        item
        for item in utils_user.find(ui.item).elements
        if any("Ask Chat" in text for text in _texts(item))
    ]
    assert chat_items
    UserInteraction(utils_user, {chat_items[0]}, None).click()
    await utils_user.should_see("User input", retries=50)

    set_containers = [
        column
        for column in utils_user.find(ui.column).elements
        if "hitl-question-set" in _classes(column)
    ]
    assert len(set_containers) == 2

    question_texts = []
    for container in set_containers:
        descendants = _descendants(container)
        labels = [node for node in descendants if isinstance(node, ui.label)]
        # Each answer field sits under its own question, inside the set, so it
        # stays next to the prompt it answers.
        inputs = [node for node in descendants if isinstance(node, ui.input)]
        assert len(inputs) == 1
        assert len(labels) == 1
        question_texts.append(str(getattr(labels[0], "text", "")))

    # The action buttons stay pinned in the footer (the single
    # ``.hitl-ask-footer`` column) so a long prompt cannot scroll them out of
    # view; the answer fields live with their questions, not here.
    footers = [
        column
        for column in utils_user.find(ui.column).elements
        if "hitl-ask-footer" in _classes(column).split()
    ]
    assert len(footers) == 1
    footer_inputs = [
        node for node in _descendants(footers[0]) if isinstance(node, ui.input)
    ]
    assert footer_inputs == []
    footer_button_texts = [
        str(getattr(node, "text", "") or "")
        for node in _descendants(footers[0])
        if isinstance(node, ui.button)
    ]
    assert "Answer" in footer_button_texts
    assert "Cancel" in footer_button_texts

    # ``find`` does not guarantee render order, so compare the questions as a
    # set here; the render order is asserted below from the ask text column's
    # slot children (which are mounted in question order).
    assert sorted(question_texts) == ["first question?", "second question?"]

    ask_texts = [
        column
        for column in utils_user.find(ui.column).elements
        if "hitl-ask-text" in _classes(column).split()
    ]
    assert len(ask_texts) == 1
    slot = getattr(ask_texts[0], "default_slot", None)
    ordered_sets = [
        child
        for child in list(getattr(slot, "children", []) or [])
        if "hitl-question-set" in _classes(child).split()
    ]
    assert len(ordered_sets) == 2
    ordered_texts = []
    for container in ordered_sets:
        labels = [
            node for node in _descendants(container) if isinstance(node, ui.label)
        ]
        assert len(labels) == 1
        ordered_texts.append(str(getattr(labels[0], "text", "")))
    assert ordered_texts == ["first question?", "second question?"]


async def test_empty_state_prompts_when_a_required_model_is_missing(
    fake_backend, utils_user
):
    """A missing required model renders the first-run setup card."""
    fake_backend.session_models = {
        "chat": {"model": "", "required": True, "credential": {}}
    }
    await utils_user.open("/")
    await utils_user.should_see("Models are not configured")
    await utils_user.should_see("Choose models")


async def test_chat_history_loads_only_when_the_chat_is_opened(
    fake_backend, utils_user
):
    """Startup loads no chat's history; opening a chat fetches it (issue 248)."""
    # Real timestamps: Windows cannot convert the epoch (0) to local time, so
    # the chat-list tooltip would fail before the second chat is drawn.
    created = 1_764_000_000.0
    fake_backend.chats = [
        {"chat_id": "c1", "title": "First Chat", "created_at": created},
        {"chat_id": "c2", "title": "Second Chat", "created_at": created},
    ]
    fake_backend.messages["c2"] = [
        {
            "role": "user",
            "content": "hello from the second chat",
            "metadata": None,
            "created_at": created,
        }
    ]

    def _history_requests() -> list[str]:
        return [
            r.url.path
            for r in fake_backend.requests
            if r.url.path.endswith(("/messages", "/events"))
        ]

    await utils_user.open("/")
    await utils_user.should_see("Second Chat", retries=50)
    # The page opens a new chat, so no stored history is needed yet.
    assert _history_requests() == []

    items = [
        item
        for item in utils_user.find(ui.item).elements
        if any(
            "Second Chat" in str(getattr(node, "text", "") or "")
            for node in [item, *item.descendants()]
        )
    ]
    assert items
    UserInteraction(utils_user, {items[0]}, None).click()
    await utils_user.should_see("hello from the second chat", retries=50)
    assert _history_requests() == ["/chat/u/c2/messages", "/chat/u/c2/events"]


async def test_session_list_shows_hydrated_chats(fake_backend, utils_user):
    """A chat returned by the backend appears in the session list."""
    fake_backend.chats = [{"chat_id": "c1", "title": "First Chat", "created_at": 0}]
    await utils_user.open("/")
    await utils_user.should_see("First Chat", retries=50)


class TestChatPreview:
    """The chat-list tooltip preview prefers the server's first query."""

    def test_prefers_the_hydrated_server_preview(self):
        chat = {
            "preview": "server query",
            "messages": [{"role": "user", "text": "local query"}],
        }
        assert _chat_preview(chat) == "server query"

    def test_falls_back_to_the_first_local_user_message(self):
        chat = {
            "messages": [
                {"role": "assistant", "text": "welcome"},
                {"role": "user", "text": "first local query"},
                {"role": "user", "text": "second"},
            ]
        }
        assert _chat_preview(chat) == "first local query"

    def test_collapses_and_truncates(self):
        chat = {"preview": "line one\nline two " + "x" * 400}
        preview = _chat_preview(chat)
        assert preview.startswith("line one line two ")
        assert preview.endswith("...")
        assert len(preview) == 200


async def test_status_pane_renders_content_blocks_with_fallback(
    fake_backend, utils_user
):
    """The status pane renders items and degrades unknown kinds/roles."""
    from typing import cast

    from klea_utils.ui.state import StateSection, ensure_chat

    chat = ensure_chat("u", "")
    section = {
        "heading": "Renderer",
        "display": "",
        "summary": "",
        "details": {},
        "preformatted": False,
        "content": [
            {
                "kind": "items",
                "items": [
                    {"text": "ok item", "role": "ok"},
                    {"text": "error item", "role": "error"},
                    {"text": "current item", "role": "current"},
                    {"text": "pending item", "role": "pending"},
                    {"text": "unknown role item", "role": "mystery"},
                ],
            },
            {"kind": "mystery", "text": "unknown kind item"},
            {"kind": "text", "text": "plain item"},
        ],
    }
    chat["state_sections"]["render"] = cast(StateSection, section)

    await utils_user.open("/")
    await utils_user.should_see("ok item")
    await utils_user.should_see("error item")
    await utils_user.should_see("current item")
    await utils_user.should_see("pending item")
    await utils_user.should_see("unknown role item")
    await utils_user.should_see("unknown kind item")
    await utils_user.should_see("plain item")


async def test_status_pane_styles_the_current_role_and_degrades_unknown_roles(
    fake_backend, utils_user
):
    """'current' items are bold; an unknown role still renders unstyled."""
    from typing import cast

    from klea_utils.ui.state import StateSection, ensure_chat

    chat = ensure_chat("u", "")
    section = {
        "heading": "Roles",
        "display": "",
        "summary": "",
        "details": {},
        "preformatted": False,
        "content": [
            {
                "kind": "items",
                "items": [
                    {"text": "bold current item", "role": "current"},
                    {"text": "mystery role item", "role": "mystery"},
                ],
            }
        ],
    }
    chat["state_sections"]["roles"] = cast(StateSection, section)

    await utils_user.open("/")
    await utils_user.should_see("bold current item")
    await utils_user.should_see("mystery role item")

    from klea_utils.ui.glyphs import UNICODE_GLYPHS

    # The pane prefixes every item with its role marker, so the rendered label
    # text carries the marker ahead of the item text.
    current_text = f"{UNICODE_GLYPHS.marker_current} bold current item"
    unknown_text = f"{UNICODE_GLYPHS.marker_plain} mystery role item"

    labels = {
        getattr(label, "text", ""): label
        for label in utils_user.find(ui.label).elements
    }

    def _css_classes(label) -> str:
        """Return a rendered label's CSS classes (version tolerant)."""
        classes = getattr(label, "_classes", None)
        if classes is None:
            attr = getattr(label, "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    assert current_text in labels
    assert unknown_text in labels
    current_classes = _css_classes(labels[current_text])
    unknown_classes = _css_classes(labels[unknown_text])
    assert "font-bold" in current_classes
    assert "font-bold" not in unknown_classes


async def test_status_pane_caps_each_section_body_with_an_inline_budget(
    fake_backend, utils_user
):
    """Every status-section body carries a per-section inline max-height.

    The body height comes from the shared ``section_budget_lines`` helper, so
    each rendered section is bounded by an inline ``max-height`` in ``rem``
    and scrolls inside itself rather than growing the drawer.  No ``Memory``
    section is rendered by the pane at all.
    """
    from typing import cast

    from klea_utils.ui.state import StateSection, ensure_chat

    # Seed a long, preformatted section: its rendered line count exceeds the
    # ceiling, so the shared helper must clamp it to the maximum budget.
    chat = ensure_chat("u", "")
    section = {
        "heading": "Budget",
        "display": "\n".join(f"line {index}" for index in range(40)),
        "summary": "",
        "details": {},
        "preformatted": True,
    }
    chat["state_sections"]["budget"] = cast(StateSection, section)

    await utils_user.open("/")
    await utils_user.should_see("Budget")

    def _inline_style(element) -> str:
        # Return an element's inline style text (version tolerant).
        raw = getattr(element, "_style", None)
        if isinstance(raw, dict):
            return "; ".join(f"{key}: {value}" for key, value in raw.items())
        if isinstance(raw, str):
            return raw
        attr = getattr(element, "style", "")
        return attr if isinstance(attr, str) else ""

    def _css_classes(element) -> str:
        # Return an element's CSS classes (version tolerant): the user
        # simulation treats a leading-dot ``find`` target as a marker, not a
        # CSS selector, so the body is located by type and filtered here.
        classes = getattr(element, "_classes", None)
        if classes is None:
            attr = getattr(element, "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    bodies = [
        element
        for element in utils_user.find(ui.column).elements
        if "status-entry-body" in _css_classes(element)
    ]
    assert bodies, "a rendered status-section body must exist"
    styles = [_inline_style(element) for element in bodies]
    assert any("max-height" in style for style in styles), styles
    assert any("rem" in style for style in styles), styles
    await utils_user.should_not_see("Memory")


async def test_status_pane_hides_not_displayed_detail_keys(fake_backend, utils_user):
    """The status pane never stringifies detail keys that are not displayed.

    Only the whitelisted detail keys are rendered: internal bookkeeping such
    as ``retry_count``/``max_retries`` must stay out of the rendered text, at
    the top level and nested, while a displayed key still shows.
    """
    from typing import cast

    from klea_utils.ui.state import StateSection, ensure_chat

    chat = ensure_chat("u", "")
    section = {
        "heading": "Details",
        "display": "",
        "summary": "",
        "details": {
            "retry_count": 1,
            "max_retries": 3,
            "route": "task",
            "nested": {"retry_count": 2, "step": 1},
        },
        "preformatted": False,
    }
    chat["state_sections"]["details"] = cast(StateSection, section)

    await utils_user.open("/")
    await utils_user.should_see("route")
    await utils_user.should_see("step")
    await utils_user.should_not_see("retry_count")
    await utils_user.should_not_see("max_retries")


async def test_status_pane_renders_no_empty_details_container(fake_backend, utils_user):
    """A filtered details block never leaves a bare ``{}`` in the pane.

    The not-displayed keys are dropped and the empty containers they leave
    behind are pruned, so a bookkeeping-only plan section renders its plan text
    with no ``{}`` block while a tool-call section with an empty value key
    renders only its legitimate key.
    """

    from klea_utils.ui.state import ensure_chat

    chat = ensure_chat("u", "")
    chat["state_sections"]["plan"] = {
        "heading": "Plan",
        "display": "Step 1: do the thing",
        "summary": "",
        "details": {"retry_count": 1, "max_retries": 3, "details": {}},
        "preformatted": True,
    }
    chat["state_sections"]["tool"] = {
        "heading": "Tool",
        "display": "",
        "summary": "",
        "details": {"arguments": {}, "route": "task"},
        "preformatted": False,
    }

    await utils_user.open("/")

    from nicegui import ui

    rendered = "\n".join(
        str(element.content) for element in utils_user.find(ui.code).elements
    )
    await utils_user.should_see("Step 1: do the thing")
    assert '"route": "task"' in rendered
    assert "{}" not in rendered
    assert "arguments" not in rendered


async def test_status_pane_shows_per_model_usage(fake_backend, utils_user):
    """The pane shows the thread total plus one row per model."""
    from klea_utils.ui.state import (
        DEFAULT_EFFORT_LABEL,
        TokenUsage,
        TokenUsageByModel,
        ensure_chat,
        format_token_usage,
        format_token_usage_compact,
        format_token_usage_lines,
    )

    chat = ensure_chat("u", "")
    total: TokenUsage = {
        "input_tokens": 10,
        "output_tokens": 4,
        "total_tokens": 14,
        "cached_tokens": 2,
    }
    by_model: TokenUsageByModel = {
        "anthropic:model-a": TokenUsage(
            input_tokens=6, output_tokens=3, total_tokens=9, cached_tokens=0
        ),
        "openai:model-b": TokenUsage(
            input_tokens=4, output_tokens=1, total_tokens=5, cached_tokens=0
        ),
    }
    chat["token_usage"] = total
    chat["token_usage_by_model"] = by_model

    await utils_user.open("/")

    from nicegui import ui

    # The breakdown lives in the usage collapsible, distinct from the Models
    # group: the total line is its heading and it starts collapsed.
    groups = [
        group
        for group in utils_user.find(ui.expansion).elements
        if "usage-group" in group.classes
    ]
    assert len(groups) == 1, "exactly one usage expansion must render"
    usage_group = groups[0]
    assert usage_group.value is False

    compact_heading = format_token_usage_compact(total)
    assert compact_heading == "10 in/4 out/2 cached"
    labels = {
        getattr(label, "text", "") for label in utils_user.find(ui.label).elements
    }
    assert compact_heading in labels

    # Expanding reveals one provider group per provider, with each model's
    # usage entry nested beneath its provider heading and rendered like the
    # total line.
    usage_group.value = True
    labels = list(utils_user.find(ui.label).elements)

    def _css_classes(label) -> str:
        """Return a rendered label's CSS classes (version tolerant)."""
        classes = getattr(label, "_classes", None)
        if classes is None:
            attr = getattr(label, "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    def _with_text(text: str) -> list:
        """Return every rendered label whose text is exactly *text*."""
        return [label for label in labels if getattr(label, "text", "") == text]

    texts = {getattr(label, "text", "") for label in labels}

    for model, usage in by_model.items():
        provider, _, model_name = model.partition(":")
        assert provider in texts
        assert model_name in texts
        # The single verbose line is split into separate input and output
        # lines, each rendered on its own and together matching the shared
        # verbose format.
        in_line, out_line = format_token_usage_lines(usage)
        assert in_line in texts
        assert out_line in texts
        assert f"{in_line} / {out_line}" == format_token_usage(usage)
        # The usage tree nests its rows: the provider heads its own list item,
        # the model and its reasoning-effort row (the ``(default)`` bucket,
        # since these ledger keys carry no ``#variant``) both use the shared
        # ``pl-4`` indent, and each usage line sits one level deeper at
        # ``pl-8``.
        for label in _with_text(provider):
            assert "pl-4" not in _css_classes(label)
        for label in _with_text(model_name):
            assert "pl-4" in _css_classes(label)
        effort_rows = _with_text(DEFAULT_EFFORT_LABEL)
        assert effort_rows, f"no {DEFAULT_EFFORT_LABEL} reasoning-effort row"
        for label in effort_rows:
            assert "pl-4" in _css_classes(label)
        for label in _with_text(in_line) + _with_text(out_line):
            assert "pl-8" in _css_classes(label)
    assert not any("{}" in text for text in texts)


async def test_status_pane_divider_closes_the_static_usage_area(
    fake_backend, utils_user
):
    """The divider ends the sticky usage header, above the scrolling sections."""
    from klea_utils.ui.state import TokenUsage, TokenUsageByModel, ensure_chat

    chat = ensure_chat("u", "")
    total: TokenUsage = {
        "input_tokens": 10,
        "output_tokens": 4,
        "total_tokens": 14,
        "cached_tokens": 2,
    }
    by_model: TokenUsageByModel = {
        "anthropic:model-a": TokenUsage(
            input_tokens=10, output_tokens=4, total_tokens=14, cached_tokens=2
        )
    }
    chat["token_usage"] = total
    chat["token_usage_by_model"] = by_model

    await utils_user.open("/")
    await utils_user.should_see("10 in/4 out/2 cached", retries=50)

    def _classes(element) -> str:
        """Return a rendered element's CSS classes (version tolerant)."""
        classes = getattr(element, "_classes", None)
        if classes is None:
            attr = getattr(element, "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    def _descendants(element) -> list:
        """Return *element*'s descendants (version tolerant)."""
        walker = getattr(element, "descendants", None)
        if callable(walker):
            return list(walker())
        slot = getattr(element, "default_slot", None)
        found = []
        for child in list(getattr(slot, "children", []) or []):
            found.append(child)
            found.extend(_descendants(child))
        return found

    sticky = [
        column
        for column in utils_user.find(ui.column).elements
        if "sticky" in _classes(column)
    ]
    assert sticky, "the usage header must be the pane's sticky column"
    header = sticky[0]

    dividers = [node for node in _descendants(header) if isinstance(node, ui.separator)]
    assert len(dividers) == 1, "exactly one divider closes the usage header"
    divider = dividers[0]

    # The divider is the header's last child and directly follows the usage
    # group, so no blank element is mounted between the usage rows and it.
    slot = getattr(header, "default_slot", None)
    children = list(getattr(slot, "children", []) or [])
    usage_index = next(
        index
        for index, child in enumerate(children)
        if "usage-group" in _classes(child)
    )
    assert children[usage_index + 1] is divider
    assert children[-1] is divider

    # The Models group abuts the usage group: no separator sits between the
    # two expansions, so the usage rows follow the model list directly.
    models_index = next(
        index
        for index, child in enumerate(children)
        if "models-group" in _classes(child)
    )
    assert models_index < usage_index
    assert not any(
        isinstance(child, ui.separator)
        for child in children[models_index + 1 : usage_index]
    )

    # The scrolling sections column never carries the divider.
    sections = [
        column
        for column in utils_user.find(ui.column).elements
        if "px-2" in _classes(column) and "pb-2" in _classes(column)
    ]
    assert sections
    assert not any(
        isinstance(node, ui.separator)
        for column in sections
        for node in _descendants(column)
    )


async def test_status_pane_renders_the_role_markers(fake_backend, utils_user):
    """Each role renders its Unicode marker; unknown roles use the plain one."""
    from typing import cast

    from klea_utils.ui.glyphs import UNICODE_GLYPHS
    from klea_utils.ui.state import ContentBlock, StateSection, ensure_chat

    chat = ensure_chat("u", "")
    section = {
        "heading": "Markers",
        "display": "",
        "summary": "",
        "details": {},
        "preformatted": False,
        "content": [
            {
                "kind": "items",
                "items": [
                    {"text": "ok item", "role": "ok"},
                    {"text": "error item", "role": "error"},
                    {"text": "current item", "role": "current"},
                    {"text": "pending item", "role": "pending"},
                    {"text": "unknown role item", "role": "mystery"},
                ],
            }
        ],
    }
    chat["state_sections"]["markers"] = cast(StateSection, section)
    # A two-item section pins the inter-item spacing: every item but the last
    # carries the spacing margin, and the last item carries none.
    spacing_content: list[ContentBlock] = [  # ty: ignore[invalid-assignment]
        {
            "kind": "items",
            "items": [
                {"text": "first spaced item", "role": "ok"},
                {"text": "second spaced item", "role": "ok"},
            ],
        }
    ]
    spacing_section: StateSection = {
        "preformatted": False,
        "heading": "Spacing",
        "display": "",
        "summary": "",
        "details": {},
        "content": spacing_content,
    }
    chat["state_sections"]["spacing"] = spacing_section

    await utils_user.open("/")
    await utils_user.should_see("ok item", retries=50)

    rendered = {
        getattr(label, "text", "") for label in utils_user.find(ui.label).elements
    }
    expected = {
        f"{UNICODE_GLYPHS.marker_ok} ok item",
        f"{UNICODE_GLYPHS.marker_error} error item",
        f"{UNICODE_GLYPHS.marker_current} current item",
        f"{UNICODE_GLYPHS.marker_pending} pending item",
        f"{UNICODE_GLYPHS.marker_plain} unknown role item",
    }
    assert expected <= rendered, f"missing markers: {sorted(expected - rendered)}"

    def _label_classes(text: str) -> str:
        """Return the CSS classes of the rendered label whose text is *text*."""
        matches = [
            element
            for element in utils_user.find(ui.label).elements
            if getattr(element, "text", "") == text
        ]
        assert matches, f"missing label: {text}"
        classes = getattr(matches[0], "_classes", None)
        if classes is None:
            attr = getattr(matches[0], "classes", "")
            classes = attr() if callable(attr) else attr
        if isinstance(classes, (list, tuple, set)):
            return " ".join(str(name) for name in classes)
        return str(classes)

    # Only items followed by another item carry the spacing margin.
    assert "mb-2" in _label_classes(f"{UNICODE_GLYPHS.marker_ok} first spaced item")
    assert "mb-2" not in _label_classes(
        f"{UNICODE_GLYPHS.marker_ok} second spaced item"
    )


def _request_json(request) -> dict:
    """Return a recorded request's JSON body (version tolerant)."""
    import json

    payload = getattr(request, "json", None)
    if isinstance(payload, dict):
        return payload
    if callable(payload):
        try:
            body = payload()
        except (ValueError, TypeError):
            body = None
        if isinstance(body, dict):
            return body
    raw = getattr(request, "content", b"") or b""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    if not raw:
        return {}
    try:
        body = json.loads(raw)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _model_settings_button(user):
    """Return the status pane's model-settings (gear) button."""
    buttons = list(user.find(ui.button).elements)

    def _icon(button) -> str:
        props = getattr(button, "_props", None)
        if isinstance(props, dict):
            return str(props.get("icon", "") or "")
        return ""

    def _haystack(button) -> str:
        parts = [
            getattr(button, "_props", ""),
            getattr(button, "text", ""),
            getattr(button, "_tooltip", ""),
        ]
        return " ".join(str(part or "") for part in parts).lower()

    # The status pane's gear is the only button whose icon is exactly
    # ``settings``; the header's exit button uses ``power_settings_new``,
    # which must never be mistaken for it.
    matches = [
        button
        for button in buttons
        if _icon(button) == "settings" and "power_settings_new" not in _haystack(button)
    ]
    if not matches:
        matches = [
            button
            for button in buttons
            if "choose models" in _haystack(button)
            and "power_settings_new" not in _haystack(button)
        ]
    assert matches, "the status pane must render a model-settings button"
    return matches[0]


def _effort_select(user):
    """Return the model dialog's reasoning-effort select."""
    selects = [
        element
        for element in user.find(ui.select).elements
        if str(getattr(element, "label", "") or "") == "Reasoning effort"
    ]
    assert selects, "the model dialog must render a reasoning-effort select"
    return selects[0]


def _save_button(user):
    """Return the model dialog's Save button."""
    buttons = [
        button
        for button in user.find(ui.button).elements
        if str(getattr(button, "text", "") or "").strip() == "Save"
    ]
    assert buttons, "the model dialog must render a Save button"
    return buttons[0]


async def _open_model_dialog(user) -> None:
    """Open the chat-scope model dialog from the status pane's gear button."""
    UserInteraction(user, {_model_settings_button(user)}, None).click()
    await user.should_see("Models for this chat", retries=50)


async def _open_chat(user, title: str, marker: str) -> None:
    """Activate the seeded chat so the model dialog opens in chat scope."""
    items = [
        item
        for item in user.find(ui.item).elements
        if any(
            title in str(getattr(node, "text", "") or "")
            for node in [item, *item.descendants()]
        )
    ]
    assert items, f"the session list must show {title!r}"
    UserInteraction(user, {items[0]}, None).click()
    await user.should_see(marker, retries=50)


async def _save_and_collect_override(user, backend) -> list[dict]:
    """Press Save and return the chat-scope override request bodies."""
    import asyncio

    UserInteraction(user, {_save_button(user)}, None).click()

    def _posts() -> list:
        found = []
        for request in backend.requests:
            path = str(getattr(getattr(request, "url", None), "path", "") or "")
            method = str(getattr(request, "method", "") or "").upper()
            if method == "POST" and path.startswith("/chat/") and "/models" in path:
                found.append(request)
        return found

    for _ in range(50):
        if _posts():
            break
        await asyncio.sleep(0.1)
    return [_request_json(request) for request in _posts()]


async def test_model_dialog_shows_and_saves_the_reasoning_effort(
    fake_backend, utils_user
):
    """The saved ``#high`` effort is shown on reopen and preserved on save."""
    fake_backend.chats = [
        {"chat_id": "c1", "title": "Effort Chat", "created_at": 1_764_000_000.0}
    ]
    fake_backend.messages["c1"] = [
        {
            "role": "user",
            "content": "effort chat ready",
            "metadata": None,
            "created_at": 1_764_000_000.0,
        }
    ]
    fake_backend.chat_models = {
        "chat": {
            "model": "openai:gpt-5.6-sol#high",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        }
    }

    await utils_user.open("/")
    await utils_user.should_see("Effort Chat", retries=50)
    await _open_chat(utils_user, "Effort Chat", "effort chat ready")
    await _open_model_dialog(utils_user)

    assert _effort_select(utils_user).value == "high"

    bodies = await _save_and_collect_override(utils_user, fake_backend)
    assert any(body.get("model") == "openai:gpt-5.6-sol#high" for body in bodies), (
        bodies
    )


async def test_model_dialog_keeps_an_uncatalogued_reasoning_effort(
    fake_backend, utils_user
):
    """An effort the catalogue does not advertise still shows and is saved."""
    fake_backend.catalogue = {"providers": [], "models": [], "capabilities": {}}
    fake_backend.chats = [
        {"chat_id": "c1", "title": "Effort Chat", "created_at": 1_764_000_000.0}
    ]
    fake_backend.messages["c1"] = [
        {
            "role": "user",
            "content": "effort chat ready",
            "metadata": None,
            "created_at": 1_764_000_000.0,
        }
    ]
    fake_backend.chat_models = {
        "chat": {
            "model": "openai:gpt-5.6-sol#high",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        }
    }

    await utils_user.open("/")
    await utils_user.should_see("Effort Chat", retries=50)
    await _open_chat(utils_user, "Effort Chat", "effort chat ready")
    await _open_model_dialog(utils_user)

    assert _effort_select(utils_user).value == "high"

    bodies = await _save_and_collect_override(utils_user, fake_backend)
    assert any(body.get("model") == "openai:gpt-5.6-sol#high" for body in bodies), (
        bodies
    )


async def test_model_dialog_use_for_all_propagates_the_reasoning_effort(
    fake_backend, utils_user
):
    """Use-for-all copies the reasoning effort onto the same-kind role."""
    import asyncio

    # The fake backend serves this whole dict from the catalogue endpoint, so
    # ``capabilities`` is what ``capabilities_for("openai")`` returns: keyed by
    # model rather than by provider.  The model list must also carry the entry,
    # or the model select drops it and the effort select never shows.
    fake_backend.catalogue = {
        "providers": ["openai"],
        "models": ["gpt-5.6-sol"],
        "capabilities": {
            "gpt-5.6-sol": {
                "temperature": False,
                "reasoning": True,
                "reasoning_options": [
                    {"type": "effort", "values": ["low", "medium", "high"]}
                ],
            }
        },
    }

    fake_backend.chats = [
        {"chat_id": "c1", "title": "Effort Chat", "created_at": 1_764_000_000.0}
    ]
    fake_backend.messages["c1"] = [
        {
            "role": "user",
            "content": "effort chat ready",
            "metadata": None,
            "created_at": 1_764_000_000.0,
        }
    ]
    fake_backend.chat_models = {
        # The chat role is seeded with the restored `#high` variant, so its
        # "Reasoning effort" select is the only one that already reads "high".
        # That value - never a set index - identifies the source role below.
        "chat": {
            "model": "openai:gpt-5.6-sol#high",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        },
        "plan": {
            "model": "openai:gpt-5.6-sol",
            "modifiable": True,
            "model_type": "text_generation",
            "credential": {"provider": "openai", "requires_key": True},
        },
    }

    await utils_user.open("/")
    await utils_user.should_see("Effort Chat", retries=50)
    await _open_chat(utils_user, "Effort Chat", "effort chat ready")
    await _open_model_dialog(utils_user)

    def _effort_selects():
        return [
            element
            for element in utils_user.find(ui.select).elements
            if str(getattr(element, "label", "") or "") == "Reasoning effort"
        ]

    effort_selects = _effort_selects()
    assert len(effort_selects) == 2, "both same-kind roles ask for an effort"

    sources = [element for element in effort_selects if element.value == "high"]
    assert len(sources) == 1, (
        "the restored variant must mark exactly one role as the source, got "
        f"{[element.value for element in effort_selects]}"
    )
    source = sources[0]

    use_all_buttons = [
        button
        for button in utils_user.find(ui.button).elements
        if str(getattr(button, "text", "") or "").strip() == "Use for all roles"
    ]
    assert len(use_all_buttons) == 2, "each same-kind role offers a use-for-all button"

    def _parents(element):
        chain = []
        node = element
        while node is not None:
            chain.append(node)
            slot = node.parent_slot
            node = slot.parent if slot is not None else None
        return chain

    source_depths = {id(node): depth for depth, node in enumerate(_parents(source))}

    def _shared_depth(button):
        """Depth in the source chain of the container shared with ``button``."""
        for _depth, node in enumerate(_parents(button)):
            if id(node) in source_depths:
                return source_depths[id(node)]
        return len(source_depths)

    # ``find(...).elements`` is a set, so the buttons cannot be indexed by
    # position.  The one sharing the deepest container with the source select is
    # the button of the source role; the other one only meets it at the dialog
    # root, which is further up the source chain.
    use_all = min(use_all_buttons, key=_shared_depth)
    UserInteraction(utils_user, {use_all}, None).click()

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 5.0
    while True:
        efforts = [element.value for element in _effort_selects()]
        if efforts and all(value == "high" for value in efforts):
            break
        assert loop.time() < deadline, (
            f"use-for-all must copy the effort onto both roles, got {efforts}"
        )
        await asyncio.sleep(0.02)

    bodies = await _save_and_collect_override(utils_user, fake_backend)
    assert bodies, "saving must post the model overrides"
    assert all(str(body.get("model", "")).endswith("#high") for body in bodies), bodies
