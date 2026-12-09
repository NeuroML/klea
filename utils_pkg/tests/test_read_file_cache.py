"""Tests for the ``read_file`` converted-document cache.

The cache is bounded by an entry count, a byte budget and a per-entry cap.
This module pins each of those behaviours plus the
``KLEA_READ_FILE_CACHE_MB`` override, using ``monkeypatch`` to isolate the
module globals so no test observes another test's cache state.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from pathlib import Path

import pytest
from klea_utils.mcp.tool_impls import read_file as read_file_module
from klea_utils.mcp.tool_impls.read_file import (
    _DEFAULT_CACHE_MAX_BYTES,
    _MAX_CACHE_ENTRIES,
    ENV_CACHE_MB,
    _cache_max_bytes,
    _converted_text,
)


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    """Give each test a fresh, empty cache and an unresolved byte budget."""
    monkeypatch.setattr(read_file_module, "_CONVERT_CACHE", OrderedDict())
    monkeypatch.setattr(read_file_module, "_CACHE_MAX_BYTES", None)
    monkeypatch.delenv(ENV_CACHE_MB, raising=False)


@pytest.fixture(autouse=True)
def stubbed_conversion(monkeypatch):
    """Convert a document to its own UTF-8 text (no anydoc dependency)."""
    monkeypatch.setattr(
        read_file_module,
        "_to_markdown",
        lambda data, suffix: data.decode("utf-8"),
    )


def write_doc(directory: Path, name: str, text: str) -> Path:
    """Write a small document under *directory* and return its path."""
    path = directory / name
    path.write_text(text, encoding="utf-8")
    return path


def cached_paths() -> list[str]:
    """Return the cached document paths, oldest first."""
    return [key[0] for key in read_file_module._CONVERT_CACHE]


def cached_bytes() -> int:
    """Return the total byte size accounted for by the cache."""
    return sum(size for _text, size in read_file_module._CONVERT_CACHE.values())


def test_entry_cap_evicts_the_oldest(tmp_path):
    """More than ``_MAX_CACHE_ENTRIES`` documents evicts the oldest entry."""
    paths = [
        write_doc(tmp_path, f"doc{index}.md", f"document {index}")
        for index in range(_MAX_CACHE_ENTRIES + 1)
    ]

    for path in paths[:_MAX_CACHE_ENTRIES]:
        assert _converted_text(path) == path.read_text(encoding="utf-8")

    assert len(cached_paths()) == _MAX_CACHE_ENTRIES

    newest = paths[_MAX_CACHE_ENTRIES]
    assert _converted_text(newest) == newest.read_text(encoding="utf-8")

    cached = cached_paths()
    assert len(cached) == _MAX_CACHE_ENTRIES
    assert str(paths[0]) not in cached
    assert str(paths[1]) in cached
    assert cached[-1] == str(newest)


def test_cache_hit_refreshes_lru_order(tmp_path):
    """A hit moves the entry to the end, so it survives the next eviction."""
    paths = [
        write_doc(tmp_path, f"doc{index}.md", f"document {index}")
        for index in range(_MAX_CACHE_ENTRIES + 1)
    ]
    for path in paths[:_MAX_CACHE_ENTRIES]:
        _converted_text(path)

    # Touch the oldest entry: it becomes the most recently used.
    assert _converted_text(paths[0]) == paths[0].read_text(encoding="utf-8")
    assert cached_paths()[-1] == str(paths[0])

    _converted_text(paths[_MAX_CACHE_ENTRIES])

    cached = cached_paths()
    assert str(paths[0]) in cached
    assert str(paths[1]) not in cached


def test_cache_hit_returns_the_text_not_the_stored_pair(tmp_path):
    """A cache hit returns the converted text, not the ``(text, size)`` pair."""
    path = write_doc(tmp_path, "doc.md", "hello cache")

    first = _converted_text(path)
    second = _converted_text(path)

    assert first == "hello cache"
    assert second == "hello cache"
    assert isinstance(second, str)


def test_stored_size_is_utf8_byte_length(tmp_path):
    """The accounted size is the encoded byte length, not the char count."""
    path = write_doc(tmp_path, "accented.md", "\u00e9\u00e9")

    assert _converted_text(path) == "\u00e9\u00e9"
    assert len(cached_paths()) == 1
    assert cached_bytes() == 4


def test_byte_budget_evicts_until_within(tmp_path, monkeypatch):
    """A budget smaller than the sum evicts oldest entries until it fits."""
    monkeypatch.setattr(read_file_module, "_CACHE_MAX_BYTES", 25)
    paths = [write_doc(tmp_path, f"doc{index}.md", "0123456789") for index in range(3)]

    for path in paths:
        assert _converted_text(path) == "0123456789"

    cached = cached_paths()
    assert cached == [str(paths[1]), str(paths[2])]
    assert cached_bytes() == 20
    budget = _cache_max_bytes()
    assert cached_bytes() <= budget


def test_oversized_entry_is_returned_but_not_cached(tmp_path, monkeypatch):
    """An entry above the per-entry cap is returned yet never stored."""
    monkeypatch.setattr(read_file_module, "_MAX_CACHE_ENTRY_BYTES", 5)
    path = write_doc(tmp_path, "big.md", "0123456789")

    assert _converted_text(path) == "0123456789"
    assert cached_paths() == []

    # Still correct on a second call, it is simply converted again.
    assert _converted_text(path) == "0123456789"
    assert cached_paths() == []


def test_default_budget_when_env_is_unset(monkeypatch):
    """Without the environment variable the default 128 MiB budget applies."""
    assert _DEFAULT_CACHE_MAX_BYTES == 128 * 1024 * 1024
    assert _cache_max_bytes() == _DEFAULT_CACHE_MAX_BYTES


def test_env_override_sets_the_byte_budget(monkeypatch):
    """``KLEA_READ_FILE_CACHE_MB`` overrides the budget, in MiB."""
    monkeypatch.setenv(ENV_CACHE_MB, "2")

    assert _cache_max_bytes() == 2 * 1024 * 1024


def test_env_override_bounds_eviction_end_to_end(tmp_path, monkeypatch):
    """The environment budget drives real eviction through ``_converted_text``."""
    monkeypatch.setenv(ENV_CACHE_MB, "0")

    path = write_doc(tmp_path, "doc.md", "0123456789")
    assert _converted_text(path) == "0123456789"

    # A zero-byte budget admits nothing that would exceed it.
    assert cached_bytes() <= _cache_max_bytes()


@pytest.mark.parametrize("raw", ["not-a-number", "-1", "-42", "  "])
def test_invalid_env_value_falls_back_to_default(raw, monkeypatch, caplog):
    """An invalid or negative value falls back to 128 MiB with a warning."""
    monkeypatch.setenv(ENV_CACHE_MB, raw)

    with caplog.at_level(logging.WARNING, logger=read_file_module.__name__):
        budget = _cache_max_bytes()

    assert budget == _DEFAULT_CACHE_MAX_BYTES == 128 * 1024 * 1024


def test_non_numeric_env_value_is_logged(monkeypatch, caplog):
    """The fallback for a non-numeric value names the variable it ignored."""
    monkeypatch.setenv(ENV_CACHE_MB, "not-a-number")

    with caplog.at_level(logging.WARNING, logger=read_file_module.__name__):
        _cache_max_bytes()

    assert any(ENV_CACHE_MB in message for message in caplog.messages)


def test_env_value_is_resolved_once(tmp_path, monkeypatch):
    """The resolved budget is memoised; a later env change is not observed."""
    monkeypatch.setenv(ENV_CACHE_MB, "1")
    assert _cache_max_bytes() == 1024 * 1024

    monkeypatch.setenv(ENV_CACHE_MB, "4")
    assert _cache_max_bytes() == 1024 * 1024
