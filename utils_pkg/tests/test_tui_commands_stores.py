#!/usr/bin/env python3
"""Focused tests for the TUI ``/stores`` command (ADR-0047).

``/stores`` records the resolved absolute path of this chat's stores
configuration file on that chat's ``stores_config`` slot; the TUI turns the
slot into the outgoing tool-call ``_meta``.  The tests drive the command
through :func:`handle_command` (the merged-catalogue entry point the TUI uses)
and assert against the per-chat state, so a run of this module alone
demonstrates the ``stores_config`` round-trip and the no-mutation-on-error
behaviour.

File: utils_pkg/tests/test_tui_commands_stores.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from klea_utils.ui.state import ChatData, chats, ensure_chat
from klea_utils.ui.tui.components.commands import (
    STORES_USAGE,
    client_commands,
    handle_command,
)

#: The chat every test drives the command for.
USER_ID = "stores-user"
CHAT_ID = "stores-chat"

#: The value a pre-existing chat starts with, so a failure can be told apart
#: from a write of the same value.
SENTINEL = "/sentinel/keep.json"


def _write_config(tmp_path: Path, name: str = "stores.json") -> Path:
    """Write a schema-valid stores configuration exercising listing/toggling."""
    config = tmp_path / name
    config.write_text(
        json.dumps(
            {
                "domains": {
                    "NeuroML": {
                        "description": "NeuroML models and sources",
                        "vector_stores": [
                            {
                                "name": "big",
                                "path": f"chroma:{tmp_path / 'big'}",
                                "description": "Large collection",
                            },
                            {"name": "small", "path": f"chroma:{tmp_path / 'small'}"},
                        ],
                        "bm25_stores": [
                            {"name": "papers", "path": str(tmp_path / "papers.pkl")}
                        ],
                    },
                    "Bare": {
                        "vector_stores": [
                            {
                                "name": "big",
                                "path": f"chroma:{tmp_path / 'other-big'}",
                            }
                        ]
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    return config


@pytest.fixture(autouse=True)
def clean_state() -> Any:
    """Empty the shared chat store around every test."""
    chats.clear()
    yield
    chats.clear()


def _run(
    text: str,
    *,
    user_id: str | None = USER_ID,
    chat_id: str | None = CHAT_ID,
) -> Any:
    """Run *text* through ``handle_command`` for the test catalogue."""
    return handle_command(
        text,
        client_commands(),
        user_id=user_id,
        chat_id=chat_id,
    )


def _text(result: Any) -> str:
    """Return the result's message text, tolerating its exact shape."""
    for attr in ("text", "message", "output", "detail", "content"):
        value = getattr(result, attr, None)
        plain = getattr(value, "plain", value)
        if isinstance(plain, str) and plain:
            return plain
        if isinstance(plain, (list, tuple)) and plain:
            return "\n".join(str(item) for item in plain)
    return str(result)


def _chat() -> ChatData:
    """Return this test's chat session dict."""
    return ensure_chat(USER_ID, CHAT_ID)


def _seed(value: str | None = SENTINEL) -> None:
    """Create the test chat with a known ``stores_config`` value."""
    _chat()["stores_config"] = value


def test_bare_stores_lists_the_configuration(tmp_path: Path) -> None:
    """Bare ``/stores`` lists the resolved configuration and writes nothing."""
    config = _write_config(tmp_path)
    _seed(str(config))
    assert not _chat().get("messages")
    result = _run("/stores")
    assert result is not None
    text = _text(result)
    assert f"Configuration: {config.resolve()}" in text
    assert "Stores (4):" in text
    assert "`NeuroML`:" in text
    assert "NeuroML models and sources" in text
    assert f"- `NeuroML/big`: chroma:{tmp_path / 'big'} - Large collection" in text
    assert f"- `NeuroML/small`: chroma:{tmp_path / 'small'}" in text
    assert f"- `NeuroML/papers`: {tmp_path / 'papers.pkl'}" in text
    assert "`Bare`:" in text
    assert "(no description)" in text
    assert _chat()["stores_config"] == str(config)


def test_list_verb_renders_the_same_listing(tmp_path: Path) -> None:
    """``/stores list`` is the explicit form of a bare ``/stores``."""
    config = _write_config(tmp_path)
    _seed(str(config))
    bare = _run("/stores")
    listed = _run("/stores list")
    assert bare is not None and listed is not None
    assert _text(bare) == _text(listed)


def test_list_marks_removed_store_and_keeps_state(tmp_path: Path) -> None:
    """A removed store is marked and the listing leaves state untouched."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/big"]
    result = _run("/stores list")
    assert result is not None
    text = _text(result)
    assert "- `NeuroML/big` (removed):" in text
    assert "- `NeuroML/small`:" in text
    assert _chat()["disabled_stores"] == ["NeuroML/big"]
    assert _chat()["stores_config"] == str(config)


def test_remove_records_the_canonical_identifier(tmp_path: Path) -> None:
    """``/stores remove`` stores the canonical ``<domain>/<store>`` id."""
    config = _write_config(tmp_path)
    _seed(str(config))
    result = _run("/stores remove NeuroML/big")
    assert result is not None
    assert "Store NeuroML/big removed for this session." in _text(result)
    assert _chat()["disabled_stores"] == ["NeuroML/big"]
    assert _chat()["stores_config"] == str(config)


def test_remove_accepts_a_unique_bare_store_name(tmp_path: Path) -> None:
    """A unique bare store name resolves to its canonical identifier."""
    config = _write_config(tmp_path)
    _seed(str(config))
    result = _run("/stores remove small")
    assert result is not None
    assert "Store NeuroML/small removed" in _text(result)
    assert _chat()["disabled_stores"] == ["NeuroML/small"]


def test_remove_is_idempotent_when_already_removed(tmp_path: Path) -> None:
    """Removing an already-removed store reports it and keeps the list."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/big"]
    result = _run("/stores remove NeuroML/big")
    assert result is not None
    assert "already removed" in _text(result)
    assert _chat()["disabled_stores"] == ["NeuroML/big"]


@pytest.mark.parametrize("verb", ["remove", "enable"])
@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ("nope", "Unknown store"),
        ("big", "ambiguous"),
    ],
)
def test_toggle_rejects_unknown_or_ambiguous_target(
    tmp_path: Path, verb: str, target: str, expected: str
) -> None:
    """Unknown and ambiguous targets fail before changing chat state."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/small"]
    result = _run(f"/stores {verb} {target}")
    assert result is not None
    assert expected in _text(result)
    assert _chat()["disabled_stores"] == ["NeuroML/small"]
    assert _chat()["stores_config"] == str(config)


@pytest.mark.parametrize(
    "text",
    ["/stores remove", "/stores enable", "/stores remove a b"],
)
def test_toggle_usage_error_keeps_state(tmp_path: Path, text: str) -> None:
    """A missing or surplus target reports usage without writing state."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/small"]
    result = _run(text)
    assert result is not None
    assert STORES_USAGE in _text(result)
    assert _chat()["disabled_stores"] == ["NeuroML/small"]
    assert _chat()["stores_config"] == str(config)


@pytest.mark.parametrize(
    "text",
    [
        "/stores remove NeuroML/big",
        "/stores enable NeuroML/big",
        "/stores clear",
    ],
)
def test_mutating_verbs_without_active_chat_are_rejected(text: str) -> None:
    """The mutating verbs refuse to run without a chat identity."""
    result = _run(text, user_id=None, chat_id=None)
    assert result is not None
    assert "No active chat" in _text(result)
    assert chats == {}


def test_enable_removes_store_from_disabled_list(tmp_path: Path) -> None:
    """``/stores enable`` re-enables a store removed for the session."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/big", "Bare/big"]
    result = _run("/stores enable NeuroML/big")
    assert result is not None
    assert "Store NeuroML/big enabled for this session." in _text(result)
    assert _chat()["disabled_stores"] == ["Bare/big"]
    assert _chat()["stores_config"] == str(config)


def test_enable_is_idempotent_when_already_enabled(tmp_path: Path) -> None:
    """Enabling an enabled store reports it and keeps the list empty."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = []
    result = _run("/stores enable NeuroML/big")
    assert result is not None
    assert "already enabled" in _text(result)
    assert _chat()["disabled_stores"] == []


def test_clear_resets_configuration_and_disabled_stores(tmp_path: Path) -> None:
    """``/stores clear`` resets both the file and the session's removals."""
    config = _write_config(tmp_path)
    _seed(str(config))
    _chat()["disabled_stores"] = ["NeuroML/big"]
    result = _run("/stores clear")
    assert result is not None
    assert "cleared" in _text(result)
    assert _chat()["stores_config"] is None
    assert _chat()["disabled_stores"] == []


def test_new_path_clears_the_previous_disabled_list(tmp_path: Path) -> None:
    """Setting a new stores file clears removals from the previous file."""
    first = _write_config(tmp_path, "first.json")
    second = _write_config(tmp_path, "second.json")
    _seed(str(first))
    _chat()["disabled_stores"] = ["NeuroML/big"]
    result = _run(f"/stores {second}")
    assert result is not None
    assert "Stores configuration set to" in _text(result)
    assert _chat()["stores_config"] == str(Path(os.path.abspath(second)))
    assert _chat()["disabled_stores"] == []


def test_no_active_chat_is_rejected(tmp_path: Path) -> None:
    """Without a chat identity the command fails before touching state."""
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    result = _run(f"/stores {config}", user_id=None, chat_id=None)
    assert result is not None
    assert "No active chat" in _text(result)
    assert chats == {}


def test_relative_path_is_rejected() -> None:
    """A relative path is refused, leaving the slot alone."""
    _seed()
    result = _run("/stores relative/stores.json")
    assert result is not None
    assert "must be absolute" in _text(result)
    assert _chat()["stores_config"] == SENTINEL


def test_missing_path_is_rejected(tmp_path: Path) -> None:
    """A non-existent absolute path is refused, leaving the slot alone."""
    _seed()
    missing = tmp_path / "does-not-exist.json"
    result = _run(f"/stores {missing}")
    assert result is not None
    assert "does not exist" in _text(result)
    assert _chat()["stores_config"] == SENTINEL


def test_directory_is_rejected(tmp_path: Path) -> None:
    """A directory is refused, leaving the slot alone."""
    _seed()
    directory = tmp_path / "stores.d"
    directory.mkdir()
    result = _run(f"/stores {directory}")
    assert result is not None
    assert "is not a file" in _text(result)
    assert _chat()["stores_config"] == SENTINEL


def test_valid_file_records_absolute_path(tmp_path: Path) -> None:
    """A real file writes its resolved absolute path into the chat."""
    _seed(None)
    config = tmp_path / "stores.json"
    config.write_text("{}", encoding="utf-8")
    result = _run(f"/stores {config}")
    assert result is not None
    assert "Stores configuration set to" in _text(result)
    assert _chat()["stores_config"] == str(Path(os.path.abspath(config)))


def test_valid_file_overwrites_previous_value(tmp_path: Path) -> None:
    """A successful ``/stores`` replaces an earlier selection."""
    _seed()
    config = tmp_path / "other-stores.json"
    config.write_text("{}", encoding="utf-8")
    _run(f"/stores {config}")
    assert _chat()["stores_config"] == str(Path(os.path.abspath(config)))


def test_tilde_resolves_against_monkeypatched_home(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """``~`` expands via HOME, then is stored as the absolute path."""
    _seed(None)
    home = tmp_path / "home"
    home.mkdir()
    config = home / "stores.json"
    config.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    # Windows expands ``~`` from USERPROFILE, not HOME, so set both.
    monkeypatch.setenv("USERPROFILE", str(home))
    result = _run("/stores ~/stores.json")
    assert result is not None
    assert "Stores configuration set to" in _text(result)
    assert _chat()["stores_config"] == str(config)


def test_clear_sets_slot_to_none() -> None:
    """``/stores clear`` resets the slot so the deployment default applies."""
    _seed()
    result = _run("/stores clear")
    assert result is not None
    assert "cleared" in _text(result)
    assert _chat()["stores_config"] is None
