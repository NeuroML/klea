#!/usr/bin/env python3
"""
Tests for the custom web theme loader, CSS generator, and CLI plumbing.

Covers ``--theme`` parsing/forwarding, valid theme application, invalid theme
rejection, and default behavior when no theme is supplied.

File: tests/test_web_theme.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import contextlib
import json
import types
from pathlib import Path
from typing import Any, cast

import klea_utils.imports as imports_module
import pytest
import typer
from klea_utils.ui import cli
from klea_utils.web_theme import (
    THEME_ENV_VAR,
    ThemeConfig,
    ThemeError,
    load_theme,
    load_theme_from_env,
    theme_css,
)
from typer.testing import CliRunner

#: Environment variable the CLI uses to forward the header logo path.
LOGO_ENV_VAR = "KLEA_WEB_LOGO"

#: Minimal PNG payload: the CLI only checks file existence and suffix.
_PNG_BYTES = b"\x89PNG\r\n\x1a\n"


def _write_theme(path: Path, data: object) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _write_logo(tmp_path: Path, name: str = "logo.png") -> Path:
    path = tmp_path / name
    path.write_bytes(_PNG_BYTES)
    return path


def _client_app():
    return cli.make_client_app(
        label="Test",
        server_url_default="http://127.0.0.1:9999",
        app_module="fake.module:app",
        tui_app_name="klea-test-tui",
        tui_prefix="klea-test",
        tui_entry="fake.module:run_tui",
        web_app_name="klea-test-web",
        web_entry="fake.module:web",
    )


def _invoke_run_web(theme: str = "", logo: str = "") -> None:
    """Call ``_run_web`` with the standard test arguments."""
    cli._run_web(
        server_url="http://127.0.0.1:9999",
        title="Test",
        subtitle="",
        disclaimer="",
        footer_text="",
        nicegui_url="127.0.0.1:0",
        storage_secret="secret",
        reload=False,
        debug=False,
        web_app_name="klea-test-web",
        app_module="fake.module:app",
        web_entry="fake.module:web",
        theme=theme,
        logo=logo,
    )


def _patch_run_web_launch(monkeypatch, tmp_path: Path) -> dict[str, Any]:
    """Patch the process launch so ``_run_web`` runs no child process."""
    monkeypatch.setattr(imports_module, "require_extra", lambda *a, **k: None)
    monkeypatch.setattr("klea_utils.proctitle.set_process_title", lambda *a, **k: None)
    monkeypatch.setattr(
        cli, "_maybe_spawn_server", lambda *a, **k: contextlib.nullcontext()
    )
    monkeypatch.setattr(
        cli.importlib.util,
        "find_spec",
        lambda name: types.SimpleNamespace(origin=str(tmp_path / "app.py")),
    )
    monkeypatch.setenv("NICEGUI_STORAGE_PATH", str(tmp_path / "nicegui"))

    calls: dict[str, Any] = {}

    def fake_run(cmd, **kwargs):
        calls["cmd"] = cmd
        calls["kwargs"] = kwargs

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    return calls


def test_load_theme_valid_partial_and_defaults(tmp_path):
    path = _write_theme(
        tmp_path / "theme.json",
        {
            "name": "Ocean",
            "colors": {"primary": "#0a84ff"},
            "light": {"--klea-control": "#111111"},
        },
    )
    cfg = load_theme(path)
    assert cfg.name == "Ocean"
    assert cfg.colors == {"primary": "#0a84ff"}
    assert cfg.light == {"--klea-control": "#111111"}
    assert cfg.dark == {}
    assert cfg.path == str(path.resolve())


def test_load_theme_accepts_dark_overrides_and_css_functions(tmp_path):
    path = _write_theme(
        tmp_path / "theme.json",
        {
            "light": {
                "--klea-bubble-user": (
                    "color-mix(in srgb, var(--q-primary) 20%, transparent)"
                )
            },
            "dark": {"--klea-control": "#e0e0e0", "--q-primary": "#64b5f6"},
        },
    )
    cfg = load_theme(path)
    assert cfg.light["--klea-bubble-user"].startswith("color-mix(")
    assert cfg.dark["--q-primary"] == "#64b5f6"


@pytest.mark.parametrize(
    ("data", "needle"),
    [
        ("{not json", "not valid JSON"),
        ([], "must contain a JSON object"),
        ({"unknown": 1}, "unknown top-level key"),
        ({"light": {"--klea-nope": "#fff"}}, "unknown token"),
        ({"colors": {"primary": "   "}}, "non-empty color string"),
        (
            {"colors": {"primary": "#fff; color: red"}},
            "characters not allowed",
        ),
        ({"colors": {"not a name": "#fff"}}, "invalid color name"),
        ({"name": "   "}, "name must be a non-empty string"),
    ],
)
def test_load_theme_rejects_invalid_files(tmp_path, data, needle):
    path = tmp_path / "bad.json"
    if isinstance(data, str):
        path.write_text(data, encoding="utf-8")
    else:
        _write_theme(path, data)

    with pytest.raises(ThemeError) as excinfo:
        load_theme(path)
    assert needle in str(excinfo.value)


def test_load_theme_missing_file(tmp_path):
    with pytest.raises(ThemeError, match="Theme file not found"):
        load_theme(tmp_path / "missing.json")


def test_load_theme_from_env_unset(monkeypatch):
    monkeypatch.delenv(THEME_ENV_VAR, raising=False)
    assert load_theme_from_env() is None


def test_load_theme_from_env_loads_file(monkeypatch, tmp_path):
    path = _write_theme(tmp_path / "theme.json", {"name": "Env"})
    monkeypatch.setenv(THEME_ENV_VAR, str(path))
    cfg = load_theme_from_env()
    assert cfg is not None
    assert cfg.name == "Env"


def test_theme_css_none_returns_empty():
    assert theme_css(None) == ""


def test_theme_css_overrides_default_tokens_in_layer():
    cfg = ThemeConfig(
        colors={"primary": "#123456"},
        light={"--klea-control": "#111111", "--q-primary": "#222222"},
        dark={"--klea-control": "#eeeeee", "--q-primary": "#abcdef"},
    )
    css = theme_css(cfg, include_colors=True)

    assert "@layer overrides" in css
    assert ":root {" in css
    assert "--klea-control: #111111;" in css
    assert "body {" in css
    assert "--q-primary: #123456 !important;" in css
    assert "--q-primary: #222222 !important;" in css
    assert "body.body--dark {" in css
    assert "--klea-control: #eeeeee;" in css
    assert "--q-primary: #abcdef !important;" in css


def test_load_theme_accepts_header_colour_tokens(tmp_path):
    """The optional header colour tokens are valid theme keys."""
    path = _write_theme(
        tmp_path / "theme.json",
        {
            "light": {"--klea-header-bg": "#0b5fff", "--klea-header-fg": "#ffffff"},
            "dark": {"--klea-header-bg": "#101010", "--klea-header-fg": "#f0f0f0"},
        },
    )
    cfg = load_theme(path)
    assert cfg.light["--klea-header-bg"] == "#0b5fff"
    assert cfg.light["--klea-header-fg"] == "#ffffff"
    assert cfg.dark["--klea-header-bg"] == "#101010"
    assert cfg.dark["--klea-header-fg"] == "#f0f0f0"


def test_theme_css_emits_header_colour_tokens():
    """Header colours land in :root (light) and body.body--dark (dark)."""
    cfg = ThemeConfig(
        light={"--klea-header-bg": "#0b5fff", "--klea-header-fg": "#ffffff"},
        dark={"--klea-header-bg": "#101010", "--klea-header-fg": "#f0f0f0"},
    )
    css = theme_css(cfg)

    assert ":root {" in css
    assert "--klea-header-bg: #0b5fff;" in css
    assert "--klea-header-fg: #ffffff;" in css
    assert "body.body--dark {" in css
    assert "--klea-header-bg: #101010;" in css
    assert "--klea-header-fg: #f0f0f0;" in css
    # Not brand tokens: no ``!important`` is added to them.
    assert "--klea-header-bg: #0b5fff !important;" not in css


def test_theme_css_omits_header_colours_by_default():
    """A theme with no header colours adds no header-token CSS."""
    cfg = ThemeConfig(light={"--klea-control": "#111111"})
    css = theme_css(cfg)

    assert "--klea-control: #111111;" in css
    assert "--klea-header-bg" not in css
    assert "--klea-header-fg" not in css
    assert theme_css(None) == ""


@pytest.mark.parametrize(
    ("token", "value", "needle"),
    [
        ("--klea-header-bg", "", "non-empty color string"),
        ("--klea-header-bg", "   ", "non-empty color string"),
        ("--klea-header-bg", "#fff; color: red", "characters not allowed"),
        ("--klea-header-bg", "{color: red}", "characters not allowed"),
        ("--klea-header-fg", "#fff\n", "characters not allowed"),
        ("--klea-header-fg", "<script>", "characters not allowed"),
    ],
)
def test_load_theme_rejects_malformed_header_colour(tmp_path, token, value, needle):
    path = _write_theme(tmp_path / "bad.json", {"light": {token: value}})

    with pytest.raises(ThemeError) as excinfo:
        load_theme(path)
    assert needle in str(excinfo.value)


def test_web_cli_passes_theme_option_to_run_web(tmp_path, monkeypatch):
    theme_file = _write_theme(
        tmp_path / "theme.json", {"colors": {"primary": "#123456"}}
    )
    captured: dict[str, object] = {}

    def fake_run_web(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_run_web", fake_run_web)
    result = CliRunner().invoke(_client_app(), ["web", "--theme", str(theme_file)])

    assert result.exit_code == 0, result.output
    assert captured["theme"] == str(theme_file)


def test_web_cli_without_theme_passes_empty_default(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run_web(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_run_web", fake_run_web)
    result = CliRunner().invoke(_client_app(), ["web"])

    assert result.exit_code == 0, result.output
    assert captured["theme"] == ""


def test_run_web_rejects_missing_theme_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(imports_module, "require_extra", lambda *a, **k: None)

    with pytest.raises(typer.Exit) as excinfo:
        _invoke_run_web(theme=str(tmp_path / "missing.json"))

    assert excinfo.value.exit_code == 1
    assert "Theme file not found" in capsys.readouterr().err


def test_run_web_rejects_invalid_theme_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(imports_module, "require_extra", lambda *a, **k: None)
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(typer.Exit) as excinfo:
        _invoke_run_web(theme=str(path))

    assert excinfo.value.exit_code == 1
    assert "not valid JSON" in capsys.readouterr().err


def test_run_web_forwards_theme_via_environment(tmp_path, monkeypatch):
    theme_file = _write_theme(
        tmp_path / "theme.json", {"colors": {"primary": "#123456"}}
    )
    calls = _patch_run_web_launch(monkeypatch, tmp_path)

    _invoke_run_web(theme=str(theme_file))

    env = calls["kwargs"]["env"]
    assert env[THEME_ENV_VAR] == str(theme_file.resolve())
    assert calls["cmd"][:2] == ["python", "app.py"]


def test_run_web_omitting_theme_does_not_set_env(tmp_path, monkeypatch):
    monkeypatch.delenv(THEME_ENV_VAR, raising=False)
    calls = _patch_run_web_launch(monkeypatch, tmp_path)

    _invoke_run_web()

    env = calls["kwargs"]["env"]
    assert THEME_ENV_VAR not in env


def test_install_theme_applies_custom_tokens_and_colors(monkeypatch):
    pytest.importorskip("nicegui")
    import klea_utils.ui.web.nicegui.components.theme as theme_module
    from klea_utils.ui.web.nicegui.components.context import PageContext

    added: list[str] = []

    class FakeDark:
        def __init__(self, value=None):
            self.value = value

        def bind_value(self, *args, **kwargs):
            pass

    monkeypatch.setattr(theme_module.ui, "add_css", lambda css: added.append(css))
    monkeypatch.setattr(theme_module.ui, "dark_mode", FakeDark)
    monkeypatch.setattr(theme_module, "user_storage_or_none", lambda: None)
    monkeypatch.setattr(theme_module, "_INCLUDE_COLORS_CSS", False)

    class FakeCtx:
        dark = None

    ctx = FakeCtx()
    cfg = ThemeConfig(
        colors={"primary": "#123456"},
        light={"--klea-surface": "#fafafa"},
        dark={"--klea-surface": "#010101"},
    )

    theme_module.install_theme(cast(PageContext, ctx), theme=cfg)

    joined = "\n".join(added)
    assert "--klea-surface: #fafafa;" in joined
    assert "--klea-surface: #010101;" in joined
    assert "--q-primary: #64b5f6 !important;" not in joined
    assert isinstance(ctx.dark, FakeDark)
    # With no user storage the widget stays in auto mode (``None``).
    assert ctx.dark.value is None


def _install_theme_with_storage(monkeypatch, storage: dict[str, object]):
    """Install the web theme against *storage* as the user-storage stand-in.

    Returns the fake page context, whose ``dark`` attribute stands in for
    ``ui.dark_mode`` so callers can assert which explicit value it received.
    """
    pytest.importorskip("nicegui")
    import klea_utils.ui.web.nicegui.components.theme as theme_module
    from klea_utils.ui.web.nicegui.components.context import PageContext

    class FakeDark:
        def __init__(self, value=None):
            self.value = value

        def bind_value(self, target_object=None, target_name=None, **_kwargs):
            # Mirror NiceGUI: a binding only pushes an already stored value.
            if isinstance(target_object, dict) and target_name in target_object:
                self.value = target_object[target_name]

        def set_value(self, value):
            self.value = value

    class FakeCtx:
        dark = None

    monkeypatch.setattr(theme_module.ui, "add_css", lambda *a, **k: None)
    monkeypatch.setattr(theme_module.ui, "dark_mode", FakeDark)
    monkeypatch.setattr(theme_module, "user_storage_or_none", lambda: storage)
    monkeypatch.setattr(theme_module, "_INCLUDE_COLORS_CSS", False)

    ctx = FakeCtx()
    cfg = ThemeConfig(light={"--klea-surface": "#fafafa"})
    theme_module.install_theme(cast(PageContext, ctx), theme=cfg)
    return ctx


def test_install_theme_fresh_session_keeps_auto_dark_mode(monkeypatch):
    """A fresh session yields auto (``None``) and no seeded ``False``."""
    store: dict[str, object] = {}

    ctx = _install_theme_with_storage(monkeypatch, store)

    assert ctx.dark.value is None
    assert store.get("dark_mode") is None


@pytest.mark.parametrize("stored", [True, False])
def test_install_theme_applies_stored_dark_mode(monkeypatch, stored):
    """A stored explicit light/dark choice still drives the widget."""
    store: dict[str, object] = {"dark_mode": stored}

    ctx = _install_theme_with_storage(monkeypatch, store)

    assert ctx.dark.value is stored
    assert store["dark_mode"] is stored


def test_apply_app_colors_from_env_uses_app_colors(monkeypatch):
    pytest.importorskip("nicegui")
    import klea_utils.ui.web.nicegui.components.theme as theme_module
    from nicegui import app as nicegui_app

    recorded: dict[str, str] = {}
    monkeypatch.setattr(
        nicegui_app,
        "colors",
        lambda **colors: recorded.update(colors),
        raising=False,
    )
    monkeypatch.setattr(theme_module, "_THEME_RESOLVED", True)
    monkeypatch.setattr(
        theme_module,
        "_ACTIVE_THEME",
        ThemeConfig(colors={"primary": "#123456"}),
    )
    monkeypatch.setattr(theme_module, "_INCLUDE_COLORS_CSS", False)

    theme_module.apply_app_colors_from_env()

    assert recorded == {"primary": "#123456"}


def test_web_cli_help_lists_logo_option():
    result = CliRunner().invoke(_client_app(), ["web", "--help"])

    assert result.exit_code == 0, result.output
    assert "--logo" in result.output


def test_web_cli_passes_logo_option_to_run_web(tmp_path, monkeypatch):
    logo_file = _write_logo(tmp_path)
    captured: dict[str, object] = {}

    def fake_run_web(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_run_web", fake_run_web)
    result = CliRunner().invoke(_client_app(), ["web", "--logo", str(logo_file)])

    assert result.exit_code == 0, result.output
    assert captured["logo"] == str(logo_file)


def test_web_cli_without_logo_passes_empty_default(monkeypatch):
    captured: dict[str, object] = {}

    def fake_run_web(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli, "_run_web", fake_run_web)
    result = CliRunner().invoke(_client_app(), ["web"])

    assert result.exit_code == 0, result.output
    assert captured["logo"] == ""


def test_run_web_rejects_missing_logo_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(imports_module, "require_extra", lambda *a, **k: None)

    with pytest.raises(typer.Exit) as excinfo:
        _invoke_run_web(logo=str(tmp_path / "missing.png"))

    assert excinfo.value.exit_code == 1
    assert "Logo file not found" in capsys.readouterr().err


def test_run_web_rejects_unsupported_logo_file(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(imports_module, "require_extra", lambda *a, **k: None)
    logo_file = _write_logo(tmp_path, name="logo.txt")

    with pytest.raises(typer.Exit) as excinfo:
        _invoke_run_web(logo=str(logo_file))

    assert excinfo.value.exit_code == 1
    assert "Unsupported logo file type" in capsys.readouterr().err


def test_run_web_forwards_logo_via_environment(tmp_path, monkeypatch):
    logo_file = _write_logo(tmp_path)
    calls = _patch_run_web_launch(monkeypatch, tmp_path)

    _invoke_run_web(logo=str(logo_file))

    env = calls["kwargs"]["env"]
    assert env[LOGO_ENV_VAR] == str(logo_file.resolve())


def test_run_web_omitting_logo_does_not_set_env(tmp_path, monkeypatch):
    monkeypatch.delenv(LOGO_ENV_VAR, raising=False)
    calls = _patch_run_web_launch(monkeypatch, tmp_path)

    _invoke_run_web()

    env = calls["kwargs"]["env"]
    assert LOGO_ENV_VAR not in env
