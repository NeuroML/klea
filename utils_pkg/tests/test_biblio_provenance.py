#!/usr/bin/env python3
"""
Tests for field-level bibliographic provenance.

File: utils_pkg/tests/test_biblio_provenance.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

from klea_utils.biblio.provenance import (
    FIELD_SOURCE_KEY,
    PROVENANCE_KEY,
    PROVENANCE_VERSION,
    SOURCE_LABELS,
    TIER_TO_LABEL,
    build_provenance_block,
    get_field_provenance,
    label_for_tier,
)

logger = logging.getLogger(__name__)


def test_constants():
    """The public constants carry their documented values."""
    assert PROVENANCE_KEY == "_provenance"
    assert FIELD_SOURCE_KEY == "_field_sources"
    assert PROVENANCE_VERSION == 1
    assert SOURCE_LABELS == frozenset(
        {
            "doi",
            "pdfmeta",
            "docling",
            "layout-regex",
            "regex",
            "chunk-heading",
            "filename-stem",
            "bibtex",
            "unknown",
        }
    )


def test_label_for_tier_maps_known_tiers():
    """Every mapped tier resolves to its documented label."""
    for tier, label in TIER_TO_LABEL.items():
        assert label_for_tier(tier) == label
    assert label_for_tier("doi-service") == "doi"
    assert label_for_tier("pdf-info") == "pdfmeta"
    for tier in (
        "docling",
        "layout-regex",
        "regex",
        "chunk-heading",
        "filename-stem",
    ):
        assert label_for_tier(tier) == tier
    assert label_for_tier("bibtex") == "bibtex"


def test_label_for_tier_unknown_default():
    """An unrecognised tier falls back to the unknown label."""
    for tier in ("no-such-tier", "", "DOI-SERVICE"):
        logger.info(f"label for {tier!r}: {label_for_tier(tier)!r}")
        assert label_for_tier(tier) == "unknown"
    assert "unknown" in SOURCE_LABELS
    assert "bibtex" in SOURCE_LABELS
    assert "filename-stem" in SOURCE_LABELS


def test_bibtex_label_round_trips_through_provenance():
    """A bibtex-labelled field survives block building and reading."""
    block = build_provenance_block({"title": "bibtex", "year": "bibtex"})
    logger.info(f"bibtex block: {block}")
    assert block["version"] == PROVENANCE_VERSION
    assert block["fields"] == {"title": "bibtex", "year": "bibtex"}
    metadata = {"title": "A title", PROVENANCE_KEY: block}
    provenance = get_field_provenance(metadata)
    assert provenance["title"] == "bibtex"
    assert provenance["year"] == "bibtex"


def test_build_provenance_block_happy_path():
    """A per-field map becomes a versioned block with the same labels."""
    block = build_provenance_block(
        {"title": "docling", "authors": "docling", "year": "pdfmeta"}
    )
    logger.info(f"block: {block}")
    assert block == {
        "version": PROVENANCE_VERSION,
        "fields": {
            "title": "docling",
            "authors": "docling",
            "year": "pdfmeta",
        },
    }


def test_build_provenance_block_filters_unknown_labels():
    """A label outside SOURCE_LABELS becomes ``unknown`` and is kept."""
    block = build_provenance_block({"title": "from-mars", "year": 42})
    assert block["fields"]["title"] == "unknown"
    assert block["fields"]["year"] == "unknown"
    assert set(block["fields"].values()) <= SOURCE_LABELS


def test_build_provenance_block_skips_internal_keys():
    """Internal underscore keys never appear in the block."""
    block = build_provenance_block(
        {
            "title": "docling",
            "_metadata_complete": "docling",
            "_sources": "doi",
        }
    )
    logger.info(f"filtered block: {block}")
    assert block["fields"] == {"title": "docling"}
    assert all(not key.startswith("_") for key in block["fields"])


def test_build_provenance_block_derives_url_doi_from_doi():
    """``url_doi`` inherits the ``doi`` field's label."""
    block = build_provenance_block({"doi": "doi", "title": "docling"})
    assert block["fields"]["doi"] == "doi"
    assert block["fields"]["url_doi"] == "doi"


def test_build_provenance_block_url_index_inherits_urls_label():
    """A ``url_<n>`` key inherits the ``urls`` field's label."""
    block = build_provenance_block(
        {"urls": "docling", "url_1": "unknown", "url_2": "unknown"}
    )
    logger.info(f"derived block: {block}")
    assert block["fields"]["url_1"] == "docling"
    assert block["fields"]["url_2"] == "docling"
    assert block["fields"]["urls"] == "docling"


def test_get_field_provenance_happy_path():
    """A well-formed block round-trips through the reader."""
    block = build_provenance_block({"title": "docling", "doi": "doi"})
    metadata = {"title": "A title", PROVENANCE_KEY: block}
    provenance = get_field_provenance(metadata)
    logger.info(f"provenance: {provenance}")
    assert provenance["title"] == "docling"
    assert provenance["doi"] == "doi"
    assert provenance["url_doi"] == "doi"


def test_get_field_provenance_missing_block():
    """A metadata dict without a provenance block yields an empty mapping."""
    assert get_field_provenance({"title": "A title"}) == {}
    assert get_field_provenance({PROVENANCE_KEY: None}) == {}


def test_get_field_provenance_malformed_block():
    """Malformed blocks are ignored rather than raising."""
    cases = [
        {PROVENANCE_KEY: "not-a-dict"},
        {PROVENANCE_KEY: ["nope"]},
        {PROVENANCE_KEY: {"version": 1, "fields": "not-a-dict"}},
        {PROVENANCE_KEY: {"version": 1}},
        {PROVENANCE_KEY: {"version": 1, "fields": {"title": {"bad": "dict"}}}},
    ]
    for metadata in cases:
        assert get_field_provenance(metadata) == {}


def test_get_field_provenance_non_dict_metadata():
    """Non-dict metadata and text metadata return empty, never raise."""
    for metadata in (None, "text", 42, [1, 2, 3]):
        assert get_field_provenance(metadata) == {}


def test_get_field_provenance_filters_invalid_labels():
    """Fields whose labels are outside SOURCE_LABELS are filtered out."""
    metadata = {
        PROVENANCE_KEY: {
            "version": PROVENANCE_VERSION,
            "fields": {"title": "docling", "year": "from-mars"},
        }
    }
    provenance = get_field_provenance(metadata)
    assert provenance == {"title": "docling"}
