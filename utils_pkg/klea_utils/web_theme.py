#!/usr/bin/env python3
"""
Custom web theme loading, validation, and CSS generation.

This module is intentionally free of NiceGUI imports so the CLI can validate
a theme file before spawning the web client process.

File: klea_utils/web_theme.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

THEME_ENV_VAR = "KLEA_WEB_THEME"

#: Tokens the built-in theme sheet defines and a custom theme may override.
ALLOWED_TOKENS = frozenset(
    {
        "--klea-control",
        "--klea-muted",
        "--klea-hint",
        "--klea-surface",
        "--klea-pane-surface",
        "--klea-bubble-user",
        "--klea-bubble-tool",
        "--klea-bubble-system",
        "--klea-attention",
        "--klea-header-bg",
        "--klea-header-fg",
        "--q-primary",
        "--q-dark-page",
    }
)

_ALLOWED_TOP_LEVEL = frozenset({"name", "colors", "light", "dark"})
_COLOR_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")
_FORBIDDEN_VALUE_CHARS = ("{", "}", ";", "<", ">", "\n", "\r")


class ThemeError(ValueError):
    """Raised when a custom theme file is missing, malformed, or invalid."""


@dataclass(frozen=True)
class ThemeConfig:
    """A validated custom theme."""

    name: str = ""
    colors: dict[str, str] = field(default_factory=dict)
    light: dict[str, str] = field(default_factory=dict)
    dark: dict[str, str] = field(default_factory=dict)
    path: str = ""


def _validate_color_value(value: Any, *, field_name: str, path: Path) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ThemeError(
            f"Theme file {path}: {field_name} must be a non-empty color string"
        )
    if any(ch in value for ch in _FORBIDDEN_VALUE_CHARS):
        raise ThemeError(
            f"Theme file {path}: {field_name} contains characters not allowed "
            "in a color value"
        )
    return value


def _parse_mapping(
    value: Any,
    *,
    field_name: str,
    path: Path,
    allowed_keys: frozenset[str] | None,
    key_kind: str,
) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ThemeError(f"Theme file {path}: {field_name} must be a JSON object")
    result: dict[str, str] = {}
    for key, raw in value.items():
        if not isinstance(key, str):
            raise ThemeError(f"Theme file {path}: {field_name} keys must be strings")
        if allowed_keys is not None and key not in allowed_keys:
            raise ThemeError(
                f"Theme file {path}: unknown {key_kind} {key!r} in {field_name} "
                f"(allowed: {', '.join(sorted(allowed_keys))})"
            )
        if allowed_keys is None and not _COLOR_NAME_RE.match(key):
            raise ThemeError(
                f"Theme file {path}: invalid color name {key!r} in {field_name}"
            )
        val = _validate_color_value(raw, field_name=f"{field_name}.{key}", path=path)
        result[key] = val
    return result


def load_theme(path: str | Path) -> ThemeConfig:
    """Load and validate a custom theme JSON file."""
    theme_path = Path(path).expanduser().resolve()
    if not theme_path.is_file():
        raise ThemeError(f"Theme file not found: {path}")
    try:
        text = theme_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ThemeError(f"Theme file {theme_path} could not be read: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ThemeError(f"Theme file {theme_path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ThemeError(f"Theme file {theme_path} must contain a JSON object")

    unknown = sorted(set(data) - _ALLOWED_TOP_LEVEL)
    if unknown:
        raise ThemeError(
            f"Theme file {theme_path}: unknown top-level key(s): {', '.join(unknown)}"
        )

    name = data.get("name", "")
    if name != "" and (not isinstance(name, str) or not name.strip()):
        raise ThemeError(f"Theme file {theme_path}: name must be a non-empty string")
    colors = _parse_mapping(
        data.get("colors", {}),
        field_name="colors",
        path=theme_path,
        allowed_keys=None,
        key_kind="color",
    )
    light = _parse_mapping(
        data.get("light", {}),
        field_name="light",
        path=theme_path,
        allowed_keys=ALLOWED_TOKENS,
        key_kind="token",
    )
    dark = _parse_mapping(
        data.get("dark", {}),
        field_name="dark",
        path=theme_path,
        allowed_keys=ALLOWED_TOKENS,
        key_kind="token",
    )
    return ThemeConfig(
        name=name, colors=colors, light=light, dark=dark, path=str(theme_path)
    )


def load_theme_from_env() -> ThemeConfig | None:
    """Load the custom theme named by ``KLEA_WEB_THEME``, if set."""
    raw = os.environ.get(THEME_ENV_VAR, "").strip()
    if not raw:
        return None
    return load_theme(raw)


def _css_declaration(token: str, value: str, *, important: bool) -> str:
    suffix = " !important" if important else ""
    return f"    {token}: {value}{suffix};\n"


def theme_css(theme: ThemeConfig | None, *, include_colors: bool = False) -> str:
    """Return theme token CSS wrapped in NiceGUI's ``overrides`` layer."""
    if theme is None:
        return ""
    root_lines: list[str] = []
    body_lines: list[str] = []
    dark_lines: list[str] = []
    if include_colors and theme.colors:
        for color_name, value in theme.colors.items():
            token = "--q-" + color_name.replace("_", "-")
            body_lines.append(_css_declaration(token, value, important=True))
    for token, value in theme.light.items():
        if token.startswith("--q-"):
            body_lines.append(_css_declaration(token, value, important=True))
        else:
            root_lines.append(_css_declaration(token, value, important=False))
    for token, value in theme.dark.items():
        dark_lines.append(
            _css_declaration(token, value, important=token.startswith("--q-"))
        )
    blocks: list[str] = []
    if root_lines:
        blocks.append("  :root {\n" + "".join(root_lines) + "  }\n")
    if body_lines:
        blocks.append("  body {\n" + "".join(body_lines) + "  }\n")
    if dark_lines:
        blocks.append("  body.body--dark {\n" + "".join(dark_lines) + "  }\n")
    if not blocks:
        return ""
    return "@layer overrides {\n" + "".join(blocks) + "}"
