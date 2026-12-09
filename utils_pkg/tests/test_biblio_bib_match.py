#!/usr/bin/env python3
"""
Tests for the BibTeX -> metadata-map matching ladder.

File: utils_pkg/tests/test_biblio_bib_match.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

from klea_utils.biblio.bib_match import (
    FUZZY_MIN_SIGNALS,
    MATCH_RULES,
    TITLE_SIMILARITY_THRESHOLD,
    MapIndex,
    MatchOutcome,
    fuzzy_signals,
    index_map,
    match_record,
    normalize_doi_key,
    title_similarity,
)
from klea_utils.biblio.bibtex import BibtexRecord

logger = logging.getLogger(__name__)

MAP = {
    "SinhaEtAl2025.pdf": {
        "DEFAULT": {
            "title": "A Great Paper on Models",
            "authors": ["Ankur Sinha", "Jane Smith"],
            "year": 2025,
            "doi": "10.1234/abc.def",
            "url_doi": "https://doi.org/10.1234/ABC.DEF",
        },
        "Introduction": {},
    },
    "Doe2020.pdf": {
        "DEFAULT": {
            "title": "A Different Study of Networks",
            "authors": ["John Doe"],
            "year": 2020,
            "doi": "10.5555/other",
        },
    },
    "Empty1999.pdf": {"DEFAULT": {}},
}


def _record(**kwargs) -> BibtexRecord:
    """Build a BibtexRecord with an unrelated citation key by default."""
    fields = {"citation_key": "Unrelated2019", "entry_type": "article"}
    fields.update(kwargs)
    return BibtexRecord(**fields)


def test_match_rules_order():
    """The ladder is evaluated in the documented order."""
    assert MATCH_RULES == ("citation_key", "file", "doi", "fuzzy")
    assert FUZZY_MIN_SIGNALS == 2


def test_index_map_builds_lookups():
    """The index carries keys, stems, DOIs and DEFAULT dicts."""
    index = index_map(MAP)
    logger.info(f"index: {index}")
    assert isinstance(index, MapIndex)
    assert index.keys == ["SinhaEtAl2025.pdf", "Doe2020.pdf", "Empty1999.pdf"]
    assert index.by_stem["sinhaetal2025"] == ["SinhaEtAl2025.pdf"]
    assert index.by_doi["10.1234/abc.def"] == [
        "SinhaEtAl2025.pdf",
        "SinhaEtAl2025.pdf",
    ]
    assert index.defaults["Doe2020.pdf"]["year"] == 2020
    assert index.defaults["Empty1999.pdf"] == {}


def test_l1_citation_key_matches_map_key_stem():
    """A citation key equal to a map key's stem wins on L1."""
    index = index_map(MAP)
    outcome = match_record(_record(citation_key="SinhaEtAl2025"), index)
    logger.info(f"L1 outcome: {outcome}")
    assert outcome.kind == "matched"
    assert outcome.rule == "citation_key"
    assert outcome.key == "SinhaEtAl2025.pdf"
    assert outcome.candidates == ["SinhaEtAl2025.pdf"]


def test_l1_citation_key_matches_full_map_key_casefolded():
    """A citation key equal to the whole filename also matches on L1."""
    index = index_map(MAP)
    outcome = match_record(_record(citation_key="sinhaetal2025.PDF"), index)
    assert outcome.kind == "matched"
    assert outcome.rule == "citation_key"
    assert outcome.key == "SinhaEtAl2025.pdf"


def test_l2_file_basename_matches_map_key():
    """A ``file`` attachment basename equal to a map key matches on L2."""
    index = index_map(MAP)
    outcome = match_record(_record(file_basenames=["Doe2020.pdf"]), index)
    logger.info(f"L2 outcome: {outcome}")
    assert outcome.kind == "matched"
    assert outcome.rule == "file"
    assert outcome.key == "Doe2020.pdf"


def test_l3_normalised_doi_matches():
    """A DOI wrapped in a URL matches the map's DOI on L3."""
    index = index_map(MAP)
    outcome = match_record(_record(doi="https://doi.org/10.5555/OTHER"), index)
    logger.info(f"L3 outcome: {outcome}")
    assert outcome.kind == "matched"
    assert outcome.rule == "doi"
    assert outcome.key == "Doe2020.pdf"


def test_l3_doi_case_insensitive_against_url_doi():
    """A casefolded DOI matches the ``url_doi`` of an entry."""
    index = index_map(MAP)
    outcome = match_record(_record(doi="10.1234/ABC.def"), index)
    assert outcome.kind == "matched"
    assert outcome.rule == "doi"
    assert outcome.key == "SinhaEtAl2025.pdf"


def test_l4_fuzzy_two_signals_match():
    """Title plus year is enough for an L4 match."""
    index = index_map(MAP)
    outcome = match_record(
        _record(
            title="A Different Study of Networks",
            first_author="Roe",
            year=2020,
        ),
        index,
    )
    logger.info(f"L4 outcome: {outcome}")
    assert outcome.kind == "matched"
    assert outcome.rule == "fuzzy"
    assert outcome.key == "Doe2020.pdf"
    assert outcome.score == 2


def test_l4_fuzzy_three_signals_match():
    """Title, first author and year all agreeing scores three."""
    index = index_map(MAP)
    outcome = match_record(
        _record(
            title="a different study of networks",
            first_author="Doe",
            year="2020",
        ),
        index,
    )
    assert outcome.kind == "matched"
    assert outcome.rule == "fuzzy"
    assert outcome.key == "Doe2020.pdf"
    assert outcome.score == 3


def test_l4_fuzzy_needs_two_signals():
    """A single agreeing signal is not a match."""
    index = index_map(MAP)
    outcome = match_record(_record(title="A Different Study of Networks"), index)
    assert outcome.kind == "none"
    assert outcome.rule is None
    assert outcome.candidates == []


def test_fuzzy_signals_counts_each_field():
    """The signal counter reports per-field agreement."""
    index = index_map(MAP)
    record = _record(
        title="A Different Study of Networks", first_author="Doe", year=2021
    )
    assert fuzzy_signals(record, index.defaults["Doe2020.pdf"]) == 2
    assert fuzzy_signals(_record(), index.defaults["Empty1999.pdf"]) == 0


def test_l1_takes_precedence_over_fuzzy():
    """An L1 hit beats an L4 hit on another entry."""
    index = index_map(MAP)
    outcome = match_record(
        _record(
            citation_key="SinhaEtAl2025",
            title="A Different Study of Networks",
            first_author="Doe",
            year=2020,
        ),
        index,
    )
    assert outcome.kind == "matched"
    assert outcome.rule == "citation_key"
    assert outcome.key == "SinhaEtAl2025.pdf"


def test_l2_takes_precedence_over_doi():
    """An L2 hit beats an L3 hit on another entry."""
    index = index_map(MAP)
    outcome = match_record(
        _record(file_basenames=["Empty1999.pdf"], doi="10.5555/other"), index
    )
    assert outcome.kind == "matched"
    assert outcome.rule == "file"
    assert outcome.key == "Empty1999.pdf"


def test_ambiguous_doi_is_reported_not_guessed():
    """Two entries sharing a DOI give an ambiguous outcome."""
    index = index_map(
        {
            "A2020.pdf": {"DEFAULT": {"doi": "10.1/shared"}},
            "B2020.pdf": {"DEFAULT": {"doi": "https://doi.org/10.1/SHARED"}},
        }
    )
    outcome = match_record(_record(doi="10.1/shared"), index)
    logger.info(f"ambiguous outcome: {outcome}")
    assert outcome.kind == "ambiguous"
    assert outcome.rule == "doi"
    assert outcome.key is None
    assert outcome.candidates == ["A2020.pdf", "B2020.pdf"]


def test_ambiguous_fuzzy_is_reported_not_guessed():
    """Equally good fuzzy candidates give an ambiguous outcome."""
    index = index_map(
        {
            "Alpha2020.pdf": {
                "DEFAULT": {
                    "title": "Shared Title",
                    "authors": ["John Doe"],
                    "year": 2020,
                }
            },
            "Beta2020.pdf": {
                "DEFAULT": {
                    "title": "Shared Title",
                    "authors": ["John Doe"],
                    "year": 2020,
                }
            },
        }
    )
    outcome = match_record(
        _record(title="Shared Title", first_author="Doe", year=2020), index
    )
    logger.info(f"ambiguous fuzzy outcome: {outcome}")
    assert outcome.kind == "ambiguous"
    assert outcome.rule == "fuzzy"
    assert outcome.key is None
    assert outcome.candidates == ["Alpha2020.pdf", "Beta2020.pdf"]
    assert outcome.score == 3


def test_fuzzy_higher_score_wins_when_clearly_better():
    """A higher signal count beats a lower one at the same level."""
    index = index_map(
        {
            "Alpha2020.pdf": {
                "DEFAULT": {
                    "title": "Shared Title",
                    "authors": ["John Doe"],
                    "year": 2020,
                }
            },
            "Beta2021.pdf": {
                "DEFAULT": {
                    "title": "Shared Title",
                    "authors": ["John Doe"],
                    "year": 2021,
                }
            },
        }
    )
    outcome = match_record(
        _record(title="Shared Title", first_author="Doe", year=2020), index
    )
    assert outcome.kind == "matched"
    assert outcome.rule == "fuzzy"
    assert outcome.key == "Alpha2020.pdf"
    assert outcome.score == 3


def test_no_match_returns_none():
    """A record unrelated to every entry yields ``kind == 'none'``."""
    index = index_map(MAP)
    outcome = match_record(
        _record(
            citation_key="Nothing2024",
            title="Unrelated Words Here",
            first_author="Nobody",
            year=1990,
            doi="10.9999/none",
            file_basenames=["nope.pdf"],
        ),
        index,
    )
    logger.info(f"no-match outcome: {outcome}")
    assert isinstance(outcome, MatchOutcome)
    assert outcome.kind == "none"
    assert outcome.rule is None
    assert outcome.key is None
    assert outcome.candidates == []
    assert outcome.score == 0


def test_none_record_fails_closed():
    """A ``None`` record never matches."""
    assert match_record(None, index_map(MAP)).kind == "none"


def test_index_map_tolerates_malformed_data():
    """Unreadable maps and entries are skipped, never raised."""
    assert index_map(None).keys == []
    assert index_map({}).keys == []
    assert index_map(["nope"]).keys == []
    index = index_map({"x.pdf": "not-a-dict", "y.pdf": {"DEFAULT": "nope"}})
    assert index.keys == ["x.pdf", "y.pdf"]
    assert index.defaults["x.pdf"] == {}
    assert index.defaults["y.pdf"] == {}


def test_flat_entry_is_used_as_default():
    """An old flat heading-keyed entry still provides matching data."""
    index = index_map({"flat.pdf": {"title": "Flat Title", "year": 2001}})
    outcome = match_record(_record(title="Flat Title", year=2001), index)
    assert outcome.kind == "matched"
    assert outcome.rule == "fuzzy"
    assert outcome.key == "flat.pdf"
    assert outcome.score == 2


def test_title_similarity():
    """Titles compare casefolded and by token overlap."""
    assert title_similarity("A Great Paper", "a great paper.") == 1.0
    assert title_similarity("A Great Paper", "Totally Different") == 0.0
    assert title_similarity("", "anything") == 0.0
    assert title_similarity(None, "anything") == 0.0
    # A single extra word drops a three-word title to 0.75, below the
    # documented threshold: L4 then relies on the author/year signals.
    assert (
        title_similarity("Paper on Models", "Paper on Models Revised")
        < TITLE_SIMILARITY_THRESHOLD
    )


def test_normalize_doi_key():
    """DOI comparison strips wrappers and casefolds."""
    assert normalize_doi_key("https://doi.org/10.1/ABC") == "10.1/abc"
    assert normalize_doi_key("doi:10.1/ABC") == "10.1/abc"
    assert normalize_doi_key("") == ""
    assert normalize_doi_key(None) == ""
