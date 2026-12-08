#!/usr/bin/env python3
"""
Read-only regression tests against the shipped metadata maps.

The maps under ``vector_stores/`` were written by a pipeline that predates
the ``_provenance`` block.  They must keep loading and linting exactly as
before: no new lint errors, no exceptions, and an empty (or unknown-only)
provenance reading.  These tests never write to the maps, and skip cleanly
when the data directory is absent (e.g. a checkout without the stores).

File: utils_pkg/tests/test_stores_shipped_map_provenance.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from klea_utils.biblio.provenance import (
    PROVENANCE_KEY,
    SOURCE_LABELS,
    get_field_provenance,
)
from klea_utils.stores.map_lint import (
    format_metadata_lint_report,
    lint_metadata_map,
)

logger = logging.getLogger(__name__)

#: Shipped maps, relative to the repository root.  Every one present is linted;
#: the provenance reading is checked per file entry below.
SHIPPED_MAP_CANDIDATES = (
    Path("vector_stores") / "nml-elife" / "metadata-map.json",
    Path("vector_stores") / "nml-elife" / "metadata-map.template.json",
)


def _repo_root() -> Path | None:
    """Return the nearest ancestor holding a ``vector_stores/`` dir, if any."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "vector_stores").is_dir():
            return parent
    return None


def _shipped_maps() -> list[Path]:
    """Return the shipped maps that are actually present (read-only)."""
    root = _repo_root()
    if root is None:
        return []
    candidates = (root / relative for relative in SHIPPED_MAP_CANDIDATES)
    return [path for path in candidates if path.is_file()]


def _load(map_path: Path) -> dict[str, Any]:
    """Read a metadata map from disk without touching it."""
    data = json.loads(map_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{map_path} is not a metadata map"
    assert data, f"{map_path} is an empty metadata map"
    return data


def _default_entries(data: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(file_name, DEFAULT dict)`` for every per-file map entry."""
    entries: list[tuple[str, dict[str, Any]]] = []
    for file_name, entry in data.items():
        if not isinstance(entry, dict):
            continue
        default = entry.get("DEFAULT")
        if isinstance(default, dict):
            entries.append((file_name, default))
    return entries


#: Resolved once at import; empty when the vector stores are not checked out.
SHIPPED_MAPS = _shipped_maps()

_MAP_IDS = [path.name for path in SHIPPED_MAPS]

pytestmark = pytest.mark.skipif(
    not SHIPPED_MAPS,
    reason="shipped metadata maps under vector_stores/ are not present",
)


@pytest.mark.parametrize("map_path", SHIPPED_MAPS, ids=_MAP_IDS)
def test_shipped_map_lints_without_provenance_errors(map_path: Path):
    """A shipped map still lints, and provenance adds no new errors."""
    data = _load(map_path)

    report = lint_metadata_map(data)
    logger.info(
        f"{map_path.name}: {report['files']} files, "
        f"{report['complete']} complete, "
        f"{len(report['issues'])} with issues"
    )

    assert report["files"] == len(data)
    # Provenance is advisory: it must never appear among the real issues.
    for file_name, issues in report["issues"].items():
        for issue in issues:
            assert PROVENANCE_KEY not in issue, (file_name, issue)

    assert isinstance(report.get("advisories", {}), dict)
    rendered = format_metadata_lint_report(report)
    assert "Metadata map:" in rendered


@pytest.mark.parametrize("map_path", SHIPPED_MAPS, ids=_MAP_IDS)
def test_shipped_map_provenance_reads_as_empty_or_unknown(map_path: Path):
    """A shipped map yields an empty or unknown-only provenance reading."""
    data = _load(map_path)

    entries = _default_entries(data)
    assert entries, f"{map_path.name} has no DEFAULT entries to check"

    for file_name, default in entries:
        provenance = get_field_provenance(default)
        logger.info(f"{map_path.name}:{file_name} provenance: {provenance}")

        assert set(provenance.values()) <= SOURCE_LABELS, (file_name, provenance)
        if provenance:
            assert set(provenance.values()) == {"unknown"}, (file_name, provenance)
        assert PROVENANCE_KEY not in default or isinstance(
            default[PROVENANCE_KEY], dict
        )


@pytest.mark.parametrize("map_path", SHIPPED_MAPS, ids=_MAP_IDS)
def test_shipped_map_is_left_untouched(map_path: Path):
    """Loading, linting and reading provenance never modifies the map."""
    before = map_path.read_bytes()

    data = _load(map_path)
    lint_metadata_map(data)
    for _, default in _default_entries(data):
        get_field_provenance(default)

    assert map_path.read_bytes() == before
