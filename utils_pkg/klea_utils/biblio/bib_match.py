#!/usr/bin/env python3
"""
Match BibTeX records to metadata-map entries.

The ``map-bib`` merge (ADR-0065, Phase 2) must decide which map entry a
BibTeX record belongs to before it can merge fields into that entry.  This
module implements the matching ladder the ADR records, evaluated in order:

``citation_key``
    L1 -- the record's citation key against a map key or that key's stem.
``file``
    L2 -- a BibTeX ``file`` attachment basename against a map key.
``doi``
    L3 -- the normalised DOI against the ``DEFAULT`` entry's DOI.
``fuzzy``
    L4 -- at least two of {title, first author, year} agree.

L1-L3 are exact comparisons after normalisation.  L4 is the only heuristic,
and it never guesses: a candidate must agree on at least
:data:`FUZZY_MIN_SIGNALS` signals, and when several candidates score equally
the outcome is ``ambiguous`` with the tied keys, so the caller skips and
reports the record instead of picking one.

See ``devdocs/adr/0065-metadata-map-provenance-and-bibtex-merge.md``.

File: klea_utils/biblio/bib_match.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .normalize import normalize_doi

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_KEY",
    "FUZZY_MIN_SIGNALS",
    "MATCH_RULES",
    "TITLE_SIMILARITY_THRESHOLD",
    "MapIndex",
    "MatchOutcome",
    "fuzzy_signals",
    "index_map",
    "match_record",
    "normalize_doi_key",
    "title_similarity",
]

#: Key of the per-file fallback entry inside a metadata-map file entry.
DEFAULT_KEY = "DEFAULT"

#: Ladder rules in evaluation order; the first rule with a candidate wins.
MATCH_RULES = ("citation_key", "file", "doi", "fuzzy")

#: How many of {title, first author, year} must agree for an L4 match.
FUZZY_MIN_SIGNALS = 2

#: Token overlap at which two titles count as the same title.
TITLE_SIMILARITY_THRESHOLD = 0.8

#: ``DEFAULT`` fields that may carry a DOI for the L3 comparison.
_DOI_FIELDS = ("doi", "url_doi")

#: Punctuation/underscore/whitespace runs collapsed by :func:`_norm_text`.
_NON_WORD_RE = re.compile(r"[\W_]+")

#: A four-digit year inside a string ``year`` field.
_YEAR_RE = re.compile(r"(\d{4})")

#: Author separators inside a map's ``authors`` string value.
_AUTHOR_SEP_RE = re.compile(r"\s+and\s+|;")


def _norm_text(value: Any) -> str:
    """Return *value* casefolded, punctuation-free and space-collapsed.

    Used for every key, stem, author and title comparison, so ``Sinha:2025``
    and ``sinha 2025`` compare equal.

    :param value: Any value (non-strings yield ``""``)
    :returns: Normalised text
    """
    if not isinstance(value, str):
        return ""
    return " ".join(_NON_WORD_RE.sub(" ", value.casefold()).split())


def normalize_doi_key(doi: Any) -> str:
    """Return *doi* in the form used for DOI comparison.

    Delegates to :func:`klea_utils.biblio.normalize.normalize_doi` (so
    ``https://doi.org/10.x/y`` and ``doi:10.x/y`` both become ``10.x/y``) and
    casefolds the result, because DOIs are case-insensitive.

    :param doi: DOI string, possibly wrapped in a URL or prefix
    :returns: Normalised, casefolded DOI, or ``""``
    """
    if not isinstance(doi, str) or not doi.strip():
        return ""
    return normalize_doi(doi).casefold()


def title_similarity(left: Any, right: Any) -> float:
    """Return how closely two titles agree, as a token-overlap ratio.

    Identical normalised titles score ``1.0``; otherwise the Jaccard ratio of
    their word sets is returned.  A missing title scores ``0.0`` so it can
    never contribute an L4 signal.

    :param left: One title
    :param right: The other title
    :returns: Similarity in ``[0.0, 1.0]``
    """
    left_norm = _norm_text(left)
    right_norm = _norm_text(right)
    if not left_norm or not right_norm:
        return 0.0
    if left_norm == right_norm:
        return 1.0
    left_tokens = set(left_norm.split())
    right_tokens = set(right_norm.split())
    union = left_tokens | right_tokens
    if not union:
        return 0.0
    return len(left_tokens & right_tokens) / len(union)


def _family_from_text(name: str) -> str:
    """Return the normalised family name of one author string.

    Handles both ``Family, Given`` and ``Given Family`` forms.

    :param name: One author name
    :returns: Normalised family name, or ``""``
    """
    text = name.strip()
    if not text:
        return ""
    if "," in text:
        return _norm_text(text.split(",", 1)[0])
    tokens = _norm_text(text).split()
    return tokens[-1] if tokens else ""


def _first_family(value: Any) -> str:
    """Return the normalised family name of the first author in *value*.

    *value* may be a list (the shape the extraction cascade writes) or a
    single string joining authors with ``;`` or ``and``.

    :param value: A map entry's ``authors`` value
    :returns: Normalised family name, or ``""``
    """
    if isinstance(value, (list, tuple)):
        for item in value:
            if isinstance(item, str) and item.strip():
                return _family_from_text(item)
        return ""
    if not isinstance(value, str):
        return ""
    return _family_from_text(_AUTHOR_SEP_RE.split(value, maxsplit=1)[0])


def _to_year(value: Any) -> int | None:
    """Return a four-digit year from an int or string value, or ``None``."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        match = _YEAR_RE.search(value)
        if match:
            return int(match.group(1))
    return None


def fuzzy_signals(record: Any, default: Any) -> int:
    """Count how many L4 signals agree between *record* and *default*.

    The signals are the normalised title (token overlap at or above
    :data:`TITLE_SIMILARITY_THRESHOLD`), the casefolded first-author family
    name, and the year.  A missing value on either side never agrees.

    :param record: :class:`~klea_utils.biblio.bibtex.BibtexRecord`
    :param default: A map entry's ``DEFAULT`` metadata dict
    :returns: Number of agreeing signals (``0``-``3``)
    """
    if not isinstance(default, dict):
        return 0
    signals = 0
    if (
        title_similarity(getattr(record, "title", None), default.get("title"))
        >= TITLE_SIMILARITY_THRESHOLD
    ):
        signals += 1
    record_family = _norm_text(getattr(record, "first_author", None))
    if record_family and record_family == _first_family(default.get("authors")):
        signals += 1
    record_year = _to_year(getattr(record, "year", None))
    if record_year is not None and record_year == _to_year(default.get("year")):
        signals += 1
    return signals


@dataclass
class MapIndex:
    """Lookup tables over a metadata map, one per ladder rule.

    :param keys: Map keys (source filenames) in map order
    :param by_name: Normalised map key -> map keys
    :param by_stem: Normalised filename stem -> map keys
    :param by_file: Exact map key -> map keys (for ``file`` basenames)
    :param by_doi: Normalised, casefolded DOI -> map keys
    :param defaults: Map key -> its ``DEFAULT`` metadata dict
    """

    keys: list[str] = field(default_factory=list)
    by_name: dict[str, list[str]] = field(default_factory=dict)
    by_stem: dict[str, list[str]] = field(default_factory=dict)
    by_file: dict[str, list[str]] = field(default_factory=dict)
    by_doi: dict[str, list[str]] = field(default_factory=dict)
    defaults: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class MatchOutcome:
    """The result of matching one BibTeX record against a map.

    :param kind: ``"matched"``, ``"ambiguous"`` or ``"none"``
    :param rule: The rule that fired (one of :data:`MATCH_RULES`), or ``None``
    :param key: The matched map key when ``kind == "matched"``
    :param candidates: Every equally acceptable map key; exactly one for a
        match, two or more for an ambiguous outcome
    :param score: Agreeing-signal count for a fuzzy match, else ``0``
    """

    kind: str
    rule: str | None = None
    key: str | None = None
    candidates: list[str] = field(default_factory=list)
    score: int = 0


def _default_entry(entry: Any) -> dict[str, Any]:
    """Return the ``DEFAULT`` metadata dict of one map entry.

    Old heading-keyed entries are a flat metadata dict with no ``DEFAULT``
    key, so the entry itself is used; anything unreadable yields ``{}``.

    :param entry: One value from the metadata map
    :returns: The metadata dict to compare against
    """
    if not isinstance(entry, dict):
        return {}
    default = entry.get(DEFAULT_KEY)
    if isinstance(default, dict):
        return default
    if DEFAULT_KEY not in entry:
        return entry
    return {}


def index_map(data: Any) -> MapIndex:
    """Build a :class:`MapIndex` from a parsed metadata map.

    Tolerates anything unreadable: a non-dict map, a non-dict entry or a
    non-dict ``DEFAULT`` is simply skipped or treated as empty rather than
    raising, so a half-edited map can still be matched against.

    :param data: Parsed metadata map (``{file_name: entry}``)
    :returns: Lookup tables for :func:`match_record`
    """
    index = MapIndex()
    if not isinstance(data, dict):
        return index
    for map_key, entry in data.items():
        if not isinstance(map_key, str):
            continue
        default = _default_entry(entry)
        index.keys.append(map_key)
        index.defaults[map_key] = default
        index.by_name.setdefault(_norm_text(map_key), []).append(map_key)
        index.by_stem.setdefault(_norm_text(Path(map_key).stem), []).append(map_key)
        index.by_file.setdefault(map_key, []).append(map_key)
        for doi_field in _DOI_FIELDS:
            doi_key = normalize_doi_key(default.get(doi_field))
            if doi_key:
                index.by_doi.setdefault(doi_key, []).append(map_key)
    logger.debug(f"indexed {len(index.keys)} map entries for BibTeX matching")
    return index


def _dedupe(values: list[str]) -> list[str]:
    """Return *values* without duplicates, preserving order."""
    seen: set[str] = set()
    unique: list[str] = []
    for value in values:
        if value not in seen:
            seen.add(value)
            unique.append(value)
    return unique


def _citation_key_candidates(record: Any, index: MapIndex) -> list[str]:
    """L1: map keys whose name or stem equals the record's citation key."""
    key = _norm_text(getattr(record, "citation_key", None))
    if not key:
        return []
    return _dedupe(index.by_name.get(key, []) + index.by_stem.get(key, []))


def _file_candidates(record: Any, index: MapIndex) -> list[str]:
    """L2: map keys exactly equal to a BibTeX ``file`` attachment basename."""
    candidates: list[str] = []
    for value in getattr(record, "file_basenames", None) or []:
        if not isinstance(value, str) or not value.strip():
            continue
        candidates.extend(index.by_file.get(value, []))
        basename = Path(value).name
        if basename != value:
            candidates.extend(index.by_file.get(basename, []))
    return _dedupe(candidates)


def _doi_candidates(record: Any, index: MapIndex) -> list[str]:
    """L3: map keys whose ``DEFAULT`` DOI equals the record's DOI."""
    doi_key = normalize_doi_key(getattr(record, "doi", None))
    if not doi_key:
        return []
    return _dedupe(index.by_doi.get(doi_key, []))


def _outcome(rule: str, candidates: list[str]) -> MatchOutcome:
    """Turn an exact-rule candidate list into a match or an ambiguity."""
    if len(candidates) == 1:
        return MatchOutcome(
            kind="matched", rule=rule, key=candidates[0], candidates=list(candidates)
        )
    logger.debug(f"{rule}: ambiguous between {candidates}")
    return MatchOutcome(kind="ambiguous", rule=rule, candidates=list(candidates))


def _fuzzy_outcome(record: Any, index: MapIndex) -> MatchOutcome:
    """L4: match on signals, refusing to break a tie by guessing."""
    scores = {
        map_key: fuzzy_signals(record, index.defaults.get(map_key, {}))
        for map_key in index.keys
    }
    eligible = {
        key: score for key, score in scores.items() if score >= FUZZY_MIN_SIGNALS
    }
    if not eligible:
        return MatchOutcome(kind="none")
    best = max(eligible.values())
    best_keys = [map_key for map_key in index.keys if eligible.get(map_key) == best]
    if len(best_keys) == 1:
        return MatchOutcome(
            kind="matched",
            rule="fuzzy",
            key=best_keys[0],
            candidates=best_keys,
            score=best,
        )
    logger.debug(f"fuzzy: ambiguous between {best_keys} (score {best})")
    return MatchOutcome(
        kind="ambiguous", rule="fuzzy", candidates=best_keys, score=best
    )


def match_record(record: Any, index: MapIndex) -> MatchOutcome:
    """Match one BibTeX record against an indexed metadata map.

    The ladder is evaluated strictly in :data:`MATCH_RULES` order and the
    first rule that yields any candidate decides the outcome: an exact rule
    with one candidate is a match, with several it is ``ambiguous`` (and the
    ladder stops, so a later rule can never override that ambiguity).  Only
    when L1-L3 all yield nothing is the fuzzy rule tried.

    :param record: :class:`~klea_utils.biblio.bibtex.BibtexRecord` to place
    :param index: Index built by :func:`index_map`
    :returns: The match, ambiguity or no-match outcome
    """
    if record is None or not isinstance(index, MapIndex):
        return MatchOutcome(kind="none")
    for rule, finder in (
        ("citation_key", _citation_key_candidates),
        ("file", _file_candidates),
        ("doi", _doi_candidates),
    ):
        candidates = finder(record, index)
        if candidates:
            return _outcome(rule, candidates)
    return _fuzzy_outcome(record, index)
