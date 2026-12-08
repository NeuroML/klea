#!/usr/bin/env python3
"""
LLM-free linting of a metadata map.

File: klea_utils/stores/map_lint.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from klea_utils.biblio.provenance import PROVENANCE_KEY, get_field_provenance
from klea_utils.stores.metadata import SHARED_DOC_METADATA_KEYS

logger = logging.getLogger(__name__)

#: Core bibliographic fields a complete DEFAULT entry should carry -- the
#: shared document fields every chunk inherits.  Derived (not duplicated)
#: so a change to the stored schema is picked up here.
CORE_FIELDS = tuple(sorted(SHARED_DOC_METADATA_KEYS))

#: Internal metadata keys the lint understands.  ``_provenance`` is written by
#: the ingestion pipeline, so it is expected in an entry -- a known key, not an
#: unexpected extra one, and never reported as a missing core field.
KNOWN_INTERNAL_KEYS = frozenset({PROVENANCE_KEY})

#: Prefix marking a provenance note as advisory.  Advisories never fail a lint
#: and never change the outcome of another check; they only tell the reviewer
#: which fields have no (or an unknown) source.
PROVENANCE_ADVISORY_PREFIX = "advisory"

#: DEFAULT entries with more than this many ``url*`` keys almost certainly
#: picked up reference URLs during extraction (a paper typically carries a
#: DOI page, a journal page, and a couple of extras).
URL_WARN_THRESHOLD = 5

#: Earliest plausible publication year.  Anything before this is flagged.
YEAR_MIN = 1800

#: Latest plausible publication year: the current year plus a small
#: margin for in-press/early-access items (a hardcoded far-future cap
#: would go stale as the current year advances).
YEAR_MAX = datetime.now(UTC).year + 2

#: Tokenize a filename stem for the year-vs-filename heuristic, e.g.
#: ``SinhaEtAl2025.pdf`` -> the ``2025`` group.
_STEM_YEAR_RE = re.compile(r"(\d{4})")

#: A DOI is ``prefix/suffix`` -- two segments, neither a URL path tail.
#: Anything containing ``.pdf`` or a second slash is suspicious.
_BOGUS_DOI_RE = re.compile(r"\.pdf\b|/[^/]+/")

#: Titles that indicate the stem-fallback (or an unhelpful extraction)
#: was used instead of a real title.
_SUSPICIOUS_TITLES = {"untitled", "untitled document", "no title", "unknown"}


def _filename_year(file_name: str) -> int | None:
    """Return a 4-digit year found in a source filename stem, if any.

    Looks for a 4-digit group that falls in the plausible publication
    range; ``None`` when the name carries no usable year.
    """
    stem = Path(file_name).stem
    for match in _STEM_YEAR_RE.findall(stem):
        year = int(match)
        if YEAR_MIN <= year <= YEAR_MAX:
            return year
    return None


def _is_flat_metadata_entry(entry: dict[str, Any]) -> bool:
    """True when *entry* holds a flat metadata dict, not the per-file map shape.

    A per-file map entry is ``{"DEFAULT": {...}, "heading chain": {...}}``
    -- a dict of dicts that always carries a ``"DEFAULT"`` key.  Older
    maps keyed directly by headings store the metadata dict itself (e.g.
    ``{"title": ..., "url": ...}``), so the entry has no ``"DEFAULT"``
    and at least one non-dict value (a string, list, int, ...).
    """
    return "DEFAULT" not in entry and any(
        not isinstance(value, dict) for value in entry.values()
    )


def lint_file_metadata(file_name: str, entry: dict[str, Any]) -> list[str]:
    """Return human-readable issues for one metadata-map file entry.

    *entry* is the per-file dict from a metadata map: a ``"DEFAULT"``
    metadata dict plus one dict per heading chain (empty ``{}``
    placeholders in a generated template).  A flat metadata dict (the
    old heading-keyed format) is reported as a single structural issue
    instead of a misleading list of missing fields.

    :param file_name: Source filename (used for the year-vs-stem check)
    :param entry: Per-file metadata-map entry
    :returns: Sorted list of issue strings; empty when the entry is clean
    """
    issues: list[str] = []

    if _is_flat_metadata_entry(entry):
        issues.append(
            "old flat format: entry is a metadata dict, not "
            "{'DEFAULT': {...}, 'heading > chain': {...}}"
        )
        return issues

    default = entry.get("DEFAULT", {})

    missing = [f for f in CORE_FIELDS if f not in default]
    if missing:
        issues.append(f"missing: {', '.join(missing)}")

    title = default.get("title")
    if isinstance(title, str):
        if title.strip().lower() in _SUSPICIOUS_TITLES:
            issues.append(f"suspicious title: {title!r} (looks like a fallback)")
        elif title.strip().lower() == Path(file_name).stem.lower():
            issues.append(
                f"title matches the filename stem: {title!r} (extraction failed?)"
            )

    doi = default.get("doi")
    if isinstance(doi, str) and _BOGUS_DOI_RE.search(doi):
        issues.append(f"suspicious DOI: {doi!r}")

    year = default.get("year")
    if isinstance(year, int):
        if not (YEAR_MIN <= year <= YEAR_MAX):
            issues.append(f"implausible year: {year}")
        else:
            stem_year = _filename_year(file_name)
            if stem_year is not None and stem_year != year:
                issues.append(
                    f"year {year} differs from the year in the filename ({stem_year})"
                )
    elif year is not None and not isinstance(year, int):
        issues.append(f"year is not an integer: {year!r}")

    if "venue" in default and "journal" not in default:
        issues.append("stale 'venue' key: rename to 'journal'")

    url_keys = [k for k in default if k.startswith("url")]
    if len(url_keys) > URL_WARN_THRESHOLD:
        issues.append(
            f"{len(url_keys)} url* keys (exceeds {URL_WARN_THRESHOLD}; "
            "looks like reference URLs leaked into the metadata)"
        )

    return issues


def lint_file_provenance(file_name: str, entry: dict[str, Any]) -> list[str]:
    """Return advisory notes about one entry's field-level provenance.

    Provenance is advisory metadata.  A map written before the ``_provenance``
    block existed, or an entry whose fields could not be attributed, still
    lints cleanly: these notes never join the issues returned by
    :func:`lint_file_metadata`, so no existing check changes its outcome.
    They simply tell the reviewer which fields to double-check.

    :param file_name: Source filename (used for logging only)
    :param entry: Per-file metadata-map entry
    :returns: Zero or more advisory strings; empty when provenance is present
        and complete
    """
    if _is_flat_metadata_entry(entry):
        return []

    default = entry.get("DEFAULT", {})
    block = default.get(PROVENANCE_KEY)
    if not isinstance(block, dict):
        advisory = (
            f"{PROVENANCE_ADVISORY_PREFIX}: no {PROVENANCE_KEY} block, "
            "field sources are untracked"
        )
        logger.debug(f"{file_name}: {advisory}")
        return [advisory]

    provenance = get_field_provenance(default)
    advisories: list[str] = []
    if not provenance:
        advisories.append(
            f"{PROVENANCE_ADVISORY_PREFIX}: {PROVENANCE_KEY} block carries "
            "no usable field labels"
        )
    unknown = sorted(field for field, label in provenance.items() if label == "unknown")
    if unknown:
        advisories.append(
            f"{PROVENANCE_ADVISORY_PREFIX}: unknown provenance for: "
            f"{', '.join(unknown)}"
        )
    unlabelled = sorted(
        field
        for field in default
        if not field.startswith("_")
        and field not in KNOWN_INTERNAL_KEYS
        and field not in provenance
    )
    if unlabelled:
        advisories.append(
            f"{PROVENANCE_ADVISORY_PREFIX}: no provenance recorded for: "
            f"{', '.join(unlabelled)}"
        )
    if advisories:
        logger.debug(f"{file_name}: provenance advisories: {advisories}")
    return advisories


def lint_metadata_map(
    data: dict[str, dict[str, Any]],
    source_files: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Lint a whole metadata map and return a structured report.

    When *source_files* is given (the basenames of the files the store
    will ingest, e.g. from
    :func:`~klea_utils.stores.utils.find_source_files`),
    the top-level keys are checked against it: a source file with no
    entry is a fatal error (the ``store`` step raises
    ``ValueError``), while a key that is not a source file is a stale
    or heading-keyed leftover that store simply ignores.  With
    ``None`` (library callers, the auto-print after ``chunk``) these
    key checks are skipped.

    :param data: Parsed metadata-map JSON (``{file_name: entry}``)
    :param source_files: Optional basenames of the source files the
        store will ingest; when given, top-level keys are validated
        against them
    :returns: dict with ``files`` (total), ``complete`` (count of
        ``_metadata_complete`` DEFAULTs), ``issues`` (``{file_name:
        [issue, ...]}`` for files with at least one issue),
        ``advisories`` (``{file_name: [note, ...]}`` provenance notes,
        informational only -- never errors), ``provenance`` (aggregate
        coverage of the same advisory data: ``files``, ``with_block``,
        ``unknown_fields``, ``unlabelled_fields`` and the ``labels``
        distribution -- also informational only), ``placeholders``
        (``{file_name: int}`` count of empty heading placeholders per
        file), ``missing_keys`` (source files with no map entry -- store
        will fail), and ``unknown_keys`` (map keys that are not source
        files -- stale/heading-keyed)
    """
    issues: dict[str, list[str]] = {}
    advisories: dict[str, list[str]] = {}
    placeholders: dict[str, int] = {}
    complete = 0
    # Provenance coverage counters.  Advisory only: they summarise what the
    # per-file advisories already report and never join ``issues``.
    provenance_blocks = 0
    provenance_files = 0
    unknown_fields = 0
    unlabelled_fields = 0
    label_counts: dict[str, int] = {}

    for file_name, entry in data.items():
        file_issues = lint_file_metadata(file_name, entry)
        if file_issues:
            issues[file_name] = file_issues

        file_advisories = lint_file_provenance(file_name, entry)
        if file_advisories:
            advisories[file_name] = file_advisories

        default = entry.get("DEFAULT", {})
        if default.get("_metadata_complete"):
            complete += 1

        # Coverage is advisory, so a flat (pre-map) entry -- one with no
        # DEFAULT block at all -- is skipped rather than counted as a
        # missing provenance block.  Reading the block never raises.
        if not _is_flat_metadata_entry(entry):
            provenance_files += 1
            field_provenance = get_field_provenance(default)
            if isinstance(default.get(PROVENANCE_KEY), dict):
                provenance_blocks += 1
            for label in field_provenance.values():
                label_counts[label] = label_counts.get(label, 0) + 1
            unknown_fields += sum(
                1 for label in field_provenance.values() if label == "unknown"
            )
            unlabelled_fields += sum(
                1
                for field in default
                if not field.startswith("_")
                and field not in KNOWN_INTERNAL_KEYS
                and field not in field_provenance
            )

        heading_placeholders = sum(
            1 for key, value in entry.items() if key != "DEFAULT" and value == {}
        )
        if heading_placeholders:
            placeholders[file_name] = heading_placeholders

    logger.debug(f"{provenance_blocks = }")
    logger.debug(f"{unknown_fields = }")
    logger.debug(f"{unlabelled_fields = }")
    logger.debug(f"{label_counts = }")

    if source_files is None:
        missing_keys: list[str] = []
        unknown_keys: list[str] = []
    else:
        known = set(source_files)
        map_keys = set(data)
        missing_keys = sorted(known - map_keys)
        unknown_keys = sorted(map_keys - known)

    return {
        "files": len(data),
        "complete": complete,
        "issues": issues,
        "advisories": advisories,
        "provenance": {
            "files": provenance_files,
            "with_block": provenance_blocks,
            "unknown_fields": unknown_fields,
            "unlabelled_fields": unlabelled_fields,
            "labels": dict(sorted(label_counts.items())),
        },
        "placeholders": placeholders,
        "missing_keys": missing_keys,
        "unknown_keys": unknown_keys,
    }


def format_metadata_lint_report(report: dict[str, Any]) -> str:
    """Render a :func:`lint_metadata_map` report as compact text."""
    files = report["files"]
    complete = report["complete"]
    issues = report["issues"]
    advisories = report.get("advisories", {})
    placeholders = report["placeholders"]
    missing_keys = report.get("missing_keys", [])
    unknown_keys = report.get("unknown_keys", [])

    lines = [
        (
            f"Metadata map: {files} files, {complete} complete, "
            f"{files - complete} need review"
        )
    ]

    if missing_keys:
        lines.append("")
        lines.append(
            f"Source files with no entry (store will FAIL): {len(missing_keys)}"
        )
        for name in missing_keys:
            lines.append(f"  {name}")

    if unknown_keys:
        lines.append("")
        lines.append(
            f"Map keys that are not source files (heading-keyed or stale): "
            f"{len(unknown_keys)}"
        )
        for name in unknown_keys:
            lines.append(f"  {name}")

    if issues:
        lines.append("")
        lines.append("Needs review:")
        for file_name in sorted(issues):
            lines.append(f"  {file_name}")
            for issue in issues[file_name]:
                lines.append(f"    - {issue}")

    provenance = report.get("provenance")
    if provenance:
        coverage = (
            f"Provenance coverage: {provenance.get('with_block', 0)} of "
            f"{provenance.get('files', 0)} files carry a {PROVENANCE_KEY} block, "
            f"{provenance.get('unknown_fields', 0)} unknown field(s), "
            f"{provenance.get('unlabelled_fields', 0)} unlabelled field(s)"
        )
        labels = provenance.get("labels")
        if labels:
            coverage += "; labels: " + ", ".join(
                f"{label}={count}" for label, count in labels.items()
            )
        lines.append("")
        lines.append(coverage)

    if advisories:
        lines.append("")
        lines.append(
            "Provenance advisories (informational only; field sources "
            "untracked or unknown):"
        )
        for file_name in sorted(advisories):
            lines.append(f"  {file_name}")
            for advisory in advisories[file_name]:
                lines.append(f"    - {advisory}")

    if placeholders:
        total = sum(placeholders.values())
        largest = max(placeholders.items(), key=lambda item: item[1])
        lines.append("")
        lines.append(
            f"Empty heading placeholders: {total} across {len(placeholders)} files "
            f"(most: {largest[0]} with {largest[1]}) -- optional, DEFAULT is enough"
        )

    return "\n".join(lines)
