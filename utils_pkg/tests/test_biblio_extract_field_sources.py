#!/usr/bin/env python3
"""
Tests for per-field provenance labels recorded by the extraction cascade.

These drive the real ``_merge_tiers`` / ``extract_metadata_from_text``
output and inspect the ``_field_sources`` map they produce, so they fail if
the merge stops recording a field's winning tier.

File: utils_pkg/tests/test_biblio_extract_field_sources.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

from klea_utils.biblio.extract import _merge_tiers, extract_metadata_from_text
from klea_utils.biblio.provenance import FIELD_SOURCE_KEY, SOURCE_LABELS

logger = logging.getLogger(__name__)


def test_highest_precedence_tier_labels_each_field():
    """Each field is labelled by the most authoritative tier that set it."""
    tiers = [
        ("doi-service", {"title": "DOI Title"}),
        ("pdf-info", {"year": 2020, "url": "https://example.org"}),
        ("regex", {"keywords": ["kw"]}),
    ]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    field_sources = result[FIELD_SOURCE_KEY]
    logger.info(f"field sources: {field_sources}")

    assert result["title"] == "DOI Title"
    assert field_sources["title"] == "doi"
    assert field_sources["year"] == "pdfmeta"
    assert field_sources["url"] == "pdfmeta"
    assert field_sources["keywords"] == "regex"
    assert result["_sources"] == ["doi-service", "pdf-info", "regex"]


def test_empty_tier_value_does_not_claim_a_field():
    """A tier with an empty value cannot claim the field's label."""
    tiers = [
        ("doi-service", {"title": "", "authors": []}),
        ("regex", {"title": "Regex Title"}),
    ]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    field_sources = result[FIELD_SOURCE_KEY]

    assert result["title"] == "Regex Title"
    assert field_sources["title"] == "regex"
    assert "authors" not in result
    assert "doi-service" not in result["_sources"]


def test_lower_tier_cannot_relabel_a_field_already_set():
    """A field set by an authoritative tier keeps that tier's label."""
    tiers = [
        ("doi-service", {"title": "DOI Title"}),
        ("regex", {"title": "Regex Title"}),
    ]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    logger.info(f"relabel attempt result: {result}")

    assert result["title"] == "DOI Title"
    assert result[FIELD_SOURCE_KEY]["title"] == "doi"


def test_url_doi_inherits_doi_label():
    """``url_doi`` inherits the label of the ``doi`` field it derives from."""
    tiers = [("doi-service", {"doi": "10.1234/abc.5678", "title": "T"})]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    field_sources = result[FIELD_SOURCE_KEY]

    assert field_sources["doi"] == "doi"
    assert field_sources["url_doi"] == "doi"


def test_url_index_inherits_urls_label():
    """Every ``url_<n>`` split from ``urls`` inherits the ``urls`` label."""
    tiers = [("pdf-info", {"urls": ["https://a.example", "https://b.example"]})]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    field_sources = result[FIELD_SOURCE_KEY]
    logger.info(f"url provenance: {field_sources}")

    assert field_sources["urls"] == "pdfmeta"
    assert field_sources["url_1"] == "pdfmeta"
    assert field_sources["url_2"] == "pdfmeta"
    assert "url_3" not in field_sources


def test_filename_stem_fallback_title_is_labelled_filename_stem():
    """The stem title fallback carries the filename-stem process label."""
    result = _merge_tiers([], None, {}, "SinhaEtAl2025.pdf")
    logger.info(f"stem fallback result: {result}")

    assert result["title"] == "SinhaEtAl2025"
    assert result[FIELD_SOURCE_KEY]["title"] == "filename-stem"
    assert "unknown" in SOURCE_LABELS


def test_field_sources_never_contains_internal_keys():
    """Internal ``_``-prefixed keys never leak into the provenance map."""
    tiers = [
        (
            "doi-service",
            {"title": "T", "_sources": ["x"], "_metadata_complete": True},
        )
    ]

    result = _merge_tiers(tiers, None, {}, "paper.pdf")
    field_sources = result[FIELD_SOURCE_KEY]

    assert field_sources == {"title": "doi"}
    assert all(not key.startswith("_") for key in field_sources)
    assert "_metadata_complete" in result
    assert "_sources" in result


def test_from_text_records_valid_field_sources():
    """Text extraction surfaces a well-formed ``_field_sources`` map."""
    result = extract_metadata_from_text(
        "Keywords: alpha, beta\nBy: Jane Doe",
        "paper.pdf",
    )
    field_sources = result[FIELD_SOURCE_KEY]
    logger.info(f"text field sources: {field_sources}")

    assert field_sources
    assert set(field_sources.values()) <= SOURCE_LABELS
    assert all(not key.startswith("_") for key in field_sources)
    assert field_sources.get("keywords") == "regex"
    assert result["_metadata_complete"] is False
