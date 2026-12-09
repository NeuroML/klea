#!/usr/bin/env python3
"""
Merge parsed BibTeX records into a metadata map.

Phase 2 of ADR-0065: a BibTeX file is merged into an *existing* metadata map
under the constraints the ADR records.  Each record is placed with the
matching ladder in :mod:`klea_utils.biblio.bib_match`; a record that matches
ambiguously is skipped and reported, never guessed.

Writes are ``DEFAULT``-only: heading-keyed entries are left untouched, and a
conflicting existing value is reported rather than silently overwritten
(``overwrite=True`` is the explicit opt-in that flips this to
BibTeX-wins).  Every field written gets the ``bibtex`` provenance label, so
:func:`klea_utils.stores.map_lint.lint_file_provenance` names the source
instead of flagging the field ``unknown``.  ``_sources`` and
``_metadata_complete`` are deliberately not recomputed: a BibTeX import is
advisory and must not silently mark a map complete, and ``_field_sources``
is never written to the map.

:func:`merge_records` mutates *data* in memory only -- persistence is the
caller's job -- and honours ``dry_run`` by returning the report without
touching *data* at all.

See ``devdocs/adr/0065-metadata-map-provenance-and-bibtex-merge.md``.

File: klea_utils/biblio/bib_merge.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import re
from typing import Any

from .bib_match import DEFAULT_KEY, index_map, match_record
from .provenance import (
    PROVENANCE_KEY,
    build_provenance_block,
    get_field_provenance,
    label_for_tier,
)

logger = logging.getLogger(__name__)

__all__ = [
    "BIBTEX_SOURCE_TIER",
    "IMPORTED_FIELDS",
    "format_bib_merge_report",
    "imported_fields",
    "merge_records",
]

#: Extraction tier name recorded for an imported BibTeX field.  A provenance
#: label is derived from it with :func:`~klea_utils.biblio.provenance.
#: label_for_tier`, so the tier -> label mapping stays in one place.
BIBTEX_SOURCE_TIER = "bibtex"

#: ``DEFAULT`` fields this merge can fill, in the order they are reported.
IMPORTED_FIELDS = (
    "title",
    "authors",
    "year",
    "journal",
    "doi",
    "url",
    "keywords",
)

#: BibTeX ``author`` fields separate names with `` and ``.
_AUTHOR_SPLIT_RE = re.compile(r"\s+and\s+", re.IGNORECASE)

#: BibTeX ``keywords`` fields separate terms with ``,`` or ``;``.
_KEYWORD_SPLIT_RE = re.compile(r"[;,]")

#: BibTeX fields consulted for the map's ``journal``, in precedence order.
_JOURNAL_FIELDS = ("journal", "booktitle", "publisher")


def _is_empty(value: Any) -> bool:
    """True when *value* carries no information worth keeping.

    ``None``, blank strings and empty containers count as empty, so gap fill
    replaces them; every other value (including ``0``) is treated as set.

    :param value: An existing metadata value
    :returns: Whether the value is empty
    """
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return False


def _as_text(value: Any) -> str | None:
    """Return *value* stripped when it is a non-blank string, else ``None``."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _split_authors(value: Any) -> list[str]:
    """Split a BibTeX ``author`` field into names, dropping ``and others``.

    :param value: Parsed ``author`` field
    :returns: Author names in BibTeX order, de-duplicated
    """
    text = _as_text(value)
    if text is None:
        return []
    authors: list[str] = []
    for part in _AUTHOR_SPLIT_RE.split(text):
        name = part.strip()
        if not name or name.lower() == "others" or name in authors:
            continue
        authors.append(name)
    return authors


def _split_keywords(value: Any) -> list[str]:
    """Split a BibTeX ``keywords`` field on commas and semicolons.

    :param value: Parsed ``keywords`` field
    :returns: Keyword terms, de-duplicated
    """
    text = _as_text(value)
    if text is None:
        return []
    keywords: list[str] = []
    for part in _KEYWORD_SPLIT_RE.split(text):
        word = part.strip()
        if word and word not in keywords:
            keywords.append(word)
    return keywords


def _journal(fields: dict[str, str]) -> str | None:
    """Return the map ``journal`` value from a record's raw fields.

    ``journal`` is used first, then ``booktitle`` (``@inproceedings``) and
    finally ``publisher`` (``@book``), so the venue lands in the field the
    metadata map and store schema expect.

    :param fields: Parsed ``{field: value}`` map
    :returns: The venue string, or ``None``
    """
    for key in _JOURNAL_FIELDS:
        text = _as_text(fields.get(key))
        if text is not None:
            return text
    return None


def imported_fields(record: Any) -> dict[str, Any]:
    """Return the metadata-map fields *record* can contribute.

    Only :data:`IMPORTED_FIELDS` are mapped, and only when the record
    actually carries a value.  Values are kept as they appear in the BibTeX
    entry (authors/keywords as lists, ``year`` as an int), so the merge never
    invents data: a field absent from *record* is absent from the result and
    leaves the map's existing value alone.

    :param record: :class:`~klea_utils.biblio.bibtex.BibtexRecord`
    :returns: ``{map_field: value}`` for the fields the record has
    """
    fields = getattr(record, "fields", None)
    if not isinstance(fields, dict):
        fields = {}
    imported: dict[str, Any] = {}

    title = _as_text(fields.get("title")) or _as_text(getattr(record, "title", None))
    if title is not None:
        imported["title"] = title

    authors = _split_authors(fields.get("author"))
    if authors:
        imported["authors"] = authors

    year = getattr(record, "year", None)
    if isinstance(year, int) and not isinstance(year, bool):
        imported["year"] = year

    journal = _journal(fields)
    if journal is not None:
        imported["journal"] = journal

    doi = _as_text(getattr(record, "doi", None))
    if doi is not None:
        imported["doi"] = doi

    url = _as_text(fields.get("url"))
    if url is not None:
        imported["url"] = url

    keywords = _split_keywords(fields.get("keywords"))
    if keywords:
        imported["keywords"] = keywords

    return imported


def _target_default(data: dict[str, Any], map_key: str) -> dict[str, Any] | None:
    """Return the mutable metadata dict of *map_key* to merge into.

    A per-file entry's ``DEFAULT`` dict is the target.  An old flat
    heading-keyed entry (a metadata dict with no ``DEFAULT``) is its own
    target, matching how the lint and the matcher read such entries.  An
    entry that is not a dict, or whose ``DEFAULT`` is not a dict, yields
    ``None`` so the caller reports it instead of raising.

    :param data: Parsed metadata map (mutated in place)
    :param map_key: The matched map key
    :returns: The dict to write into, or ``None`` when unusable
    """
    entry = data.get(map_key)
    if not isinstance(entry, dict):
        return None
    default = entry.get(DEFAULT_KEY)
    if isinstance(default, dict):
        return default
    if DEFAULT_KEY not in entry:
        return entry
    return None


def _plan(
    default: dict[str, Any], record: Any, overwrite: bool
) -> tuple[dict[str, Any], list[str], list[dict[str, Any]]]:
    """Decide what a record would write into *default*, without mutating it.

    Gap fill is the default: a field is written only when it is absent or
    empty in *default*.  A field whose existing value differs is reported as
    a conflict and left alone unless *overwrite* is true, in which case the
    BibTeX value replaces it (still reported, so the change is visible).  An
    existing value that already equals the BibTeX value is recorded as
    identical and never rewritten.

    :param default: The entry's ``DEFAULT`` metadata dict (read only)
    :param record: :class:`~klea_utils.biblio.bibtex.BibtexRecord`
    :param overwrite: Replace conflicting existing values when true
    :returns: ``(writes, identical, conflicts)``
    """
    writes: dict[str, Any] = {}
    identical: list[str] = []
    conflicts: list[dict[str, Any]] = []
    for field, value in imported_fields(record).items():
        existing = default.get(field)
        if _is_empty(existing):
            writes[field] = value
            continue
        if existing == value:
            identical.append(field)
            continue
        conflicts.append({"field": field, "existing": existing, "bibtex": value})
        if overwrite:
            writes[field] = value
    return writes, identical, conflicts


def _stamp(default: dict[str, Any], written: list[str]) -> None:
    """Label the fields just written and refresh the provenance block.

    Each field in *written* gets the ``bibtex`` label; every other
    non-internal field keeps its existing label (and gains ``unknown`` when it
    had none), so the block stays complete exactly as the Phase 1 ingestion
    pipeline leaves it.  ``url_doi``/``url_<n>`` labels are inherited by
    :func:`~klea_utils.biblio.provenance.build_provenance_block`; internal
    keys never reach the block, and ``_field_sources`` is never written.

    :param default: The entry's ``DEFAULT`` metadata dict (mutated in place)
    :param written: Field names that were written by this merge
    """
    provenance = get_field_provenance(default)
    label = label_for_tier(BIBTEX_SOURCE_TIER)
    for field in written:
        if field.startswith("_"):
            continue
        provenance[field] = label
    for field in default:
        if not field.startswith("_"):
            provenance.setdefault(field, "unknown")
    default[PROVENANCE_KEY] = build_provenance_block(provenance)


def merge_records(
    data: Any,
    records: Any,
    dry_run: bool = False,
    overwrite: bool = False,
    problems: list[str] | None = None,
) -> dict[str, Any]:
    """Merge parsed BibTeX *records* into the metadata map *data*.

    *data* is mutated in place (``DEFAULT`` entries only) unless *dry_run* is
    true, in which case the same report is returned and *data* is left
    byte-identical -- the caller can show the planned changes before writing.
    Matched, ambiguous (skipped) and unmatched records are reported in
    separate sections; nothing is ever guessed and no error is raised for a
    map or record that cannot be used.

    :param data: Parsed metadata map (``{file_name: entry}``)
    :param records: Parsed :class:`~klea_utils.biblio.bibtex.BibtexRecord` list
    :param dry_run: Report only; do not modify *data*
    :param overwrite: Replace conflicting existing values with BibTeX values
    :param problems: Parse problems collected while reading the `.bib` file
    :returns: The merge report (see :func:`format_bib_merge_report`)
    """
    record_list = list(records or [])
    report: dict[str, Any] = {
        "bib": "",
        "map": "",
        "dry_run": bool(dry_run),
        "records": len(record_list),
        "malformed": list(problems or []),
        "matched": [],
        "ambiguous": [],
        "unmatched": [],
        "conflicts": [],
        "errors": [],
    }
    if not isinstance(data, dict):
        report["errors"].append(
            f"metadata map is not a dict ({type(data).__name__}); nothing merged"
        )
        logger.warning(f"cannot merge BibTeX: {report['errors'][-1]}")
        return report

    index = index_map(data)
    for record in record_list:
        citation_key = getattr(record, "citation_key", None) or ""
        outcome = match_record(record, index)
        if outcome.kind == "ambiguous":
            report["ambiguous"].append(
                {
                    "citation_key": citation_key,
                    "rule": outcome.rule,
                    "candidates": list(outcome.candidates),
                }
            )
            logger.info(
                f"Skipping {citation_key}: ambiguous {outcome.rule} match "
                f"between {outcome.candidates}"
            )
            continue
        if outcome.kind != "matched" or not outcome.key:
            report["unmatched"].append(citation_key)
            logger.info(f"Skipping {citation_key}: no map entry matched")
            continue

        default = _target_default(data, outcome.key)
        if default is None:
            report["errors"].append(
                f"{citation_key}: {outcome.key} has no DEFAULT entry to merge into"
            )
            logger.warning(f"cannot merge {citation_key}: {report['errors'][-1]}")
            continue

        writes, identical, conflicts = _plan(default, record, overwrite)
        for conflict in conflicts:
            report["conflicts"].append({"map_key": outcome.key, **conflict})
        if writes and not dry_run:
            default.update(writes)
            _stamp(default, list(writes))
        report["matched"].append(
            {
                "citation_key": citation_key,
                "map_key": outcome.key,
                "rule": outcome.rule,
                "fields_written": list(writes),
                "fields_identical": identical,
            }
        )
        logger.debug(
            f"merged {citation_key} into {outcome.key} via {outcome.rule}: "
            f"wrote {list(writes)}, identical {identical}, "
            f"conflicts {[c['field'] for c in conflicts]}"
        )

    logger.info(
        f"BibTeX merge{' (dry run)' if dry_run else ''}: "
        f"{len(report['matched'])} matched, {len(report['ambiguous'])} ambiguous, "
        f"{len(report['unmatched'])} unmatched, {len(report['conflicts'])} conflicts"
    )
    return report


def format_bib_merge_report(report: dict[str, Any]) -> str:
    """Render a :func:`merge_records` report as compact text.

    Five sections are printed, each only when it has entries: matched
    records, skipped ambiguous records, skipped unmatched records, conflicts,
    and malformed entries -- plus any errors and a one-line summary.  A
    dry-run report says plainly that nothing was written.

    :param report: A report from :func:`merge_records`
    :returns: The rendered report
    """
    matched = report.get("matched", [])
    ambiguous = report.get("ambiguous", [])
    unmatched = report.get("unmatched", [])
    conflicts = report.get("conflicts", [])
    malformed = report.get("malformed", [])
    errors = report.get("errors", [])
    written = sum(len(entry.get("fields_written", [])) for entry in matched)

    bib = report.get("bib") or "(bib file)"
    map_path = report.get("map") or "(metadata map)"
    header = f"BibTeX merge: {bib} -> {map_path}"
    if report.get("dry_run"):
        header += "\n(dry run: nothing was written)"

    lines = [
        header,
        (
            f"{report.get('records', 0)} records: {len(matched)} matched "
            f"({written} fields), {len(ambiguous)} ambiguous (skipped), "
            f"{len(unmatched)} unmatched, {len(conflicts)} conflicts, "
            f"{len(malformed)} malformed"
        ),
    ]

    if matched:
        lines.append("")
        lines.append("Matched:")
        for entry in matched:
            fields = ", ".join(entry.get("fields_written", [])) or "(nothing new)"
            identical = ", ".join(entry.get("fields_identical", [])) or "-"
            lines.append(
                f"  {entry.get('citation_key')} -> {entry.get('map_key')} "
                f"[{entry.get('rule')}]"
            )
            lines.append(f"    written: {fields}")
            lines.append(f"    identical: {identical}")

    if ambiguous:
        lines.append("")
        lines.append("Ambiguous (skipped, never guessed):")
        for entry in ambiguous:
            candidates = ", ".join(entry.get("candidates", []))
            lines.append(
                f"  {entry.get('citation_key')} [{entry.get('rule')}]: "
                f"tied between {candidates}"
            )

    if unmatched:
        lines.append("")
        lines.append("Unmatched (skipped):")
        for citation_key in unmatched:
            lines.append(f"  {citation_key}")

    if conflicts:
        lines.append("")
        lines.append("Conflicts (existing value differs):")
        for conflict in conflicts:
            lines.append(
                f"  {conflict.get('map_key')}: {conflict.get('field')} "
                f"existing {conflict.get('existing')!r} vs BibTeX "
                f"{conflict.get('bibtex')!r}"
            )

    if malformed:
        lines.append("")
        lines.append("Malformed entries (skipped):")
        for problem in malformed:
            lines.append(f"  {problem}")

    if errors:
        lines.append("")
        lines.append("Errors:")
        for error in errors:
            lines.append(f"  {error}")

    return "\n".join(lines)
