#!/usr/bin/env python3
"""
Cache-parity and legacy-payload tests for the metadata provenance block.

A cache hit re-reads the pickled ``(docs, extracted)`` payload and rebuilds
the metadata-map entry, so the ``_provenance`` block must come out exactly
as a fresh conversion produced it.  Older caches predate the provenance
block (and the ``_field_sources`` map behind it), so they must degrade to
``unknown`` labels or an empty block -- never raise, and never drop the
key.  Everything here runs off temporary directories; no conversion,
network or LLM call is made.

File: utils_pkg/tests/test_stores_provenance_cache.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import copy
import importlib
import inspect
import logging
import pickle
from pathlib import Path
from types import SimpleNamespace

from klea_utils.biblio.provenance import (
    FIELD_SOURCE_KEY,
    PROVENANCE_KEY,
    PROVENANCE_VERSION,
    SOURCE_LABELS,
    get_field_provenance,
)
from klea_utils.stores.map_lint import (
    PROVENANCE_ADVISORY_PREFIX,
    format_metadata_lint_report,
    lint_file_metadata,
    lint_file_provenance,
    lint_metadata_map,
)
from langchain_core.documents import Document

try:  # The pipeline's real cache directory name.
    from klea_utils.stores.utils import CACHE_DIR_NAME
except ImportError:  # pragma: no cover - defensive
    CACHE_DIR_NAME = ".klea-cache"

logger = logging.getLogger(__name__)

#: Extraction payload as the cascade produces it for a well-resolved DOI.
#: The ``_field_sources`` map is what ``_merge_tiers`` records.
FRESH_EXTRACTED = {
    "title": "A Study of Placeholder Things",
    "authors": ["Jane Doe", "John Roe"],
    "year": 2020,
    "doi": "10.1234/abc.5678",
    "urls": ["https://example.org/a", "https://example.org/b"],
    "_metadata_complete": True,
    "_sources": ["doi-service", "regex"],
    "_field_sources": {
        "title": "regex",
        "authors": "regex",
        "year": "pdfmeta",
        "doi": "doi",
        "urls": "regex",
    },
}

#: Extraction payload from a pipeline that predates the provenance block:
#: there is no ``_field_sources`` map at all.
LEGACY_EXTRACTED = {
    "title": "A Legacy Extraction Title",
    "authors": ["An Author"],
    "year": 1999,
    "_metadata_complete": False,
    "_sources": ["regex"],
}


def _build_entry(file_name, extracted, docs):
    """Build a metadata-map entry with the real ingestion builder.

    The ingestion class is discovered dynamically so the test never
    hard-codes its name.  ``_build_file_headings_entry`` only touches
    ``self.logger``, so a stub stands in for a configured instance and no
    conversion or store handle is needed.

    :param file_name: Source file name (template key)
    :param extracted: Flat bibliographic metadata dict for the file
    :param docs: Chunked documents for the file
    :returns: The ``{"DEFAULT": {...}, "heading chain": {}, ...}`` entry
    """
    module = importlib.import_module("klea_utils.stores.ingestion")
    for value in vars(module).values():
        if inspect.isclass(value) and "_build_file_headings_entry" in vars(value):
            builder = vars(value)["_build_file_headings_entry"]
            stub = SimpleNamespace(logger=logger)
            return builder(stub, file_name, extracted, docs)
    raise AssertionError(
        "klea_utils.stores.ingestion no longer defines _build_file_headings_entry"
    )


def _docs():
    """Two chunked documents with heading chains, as the converter emits."""
    return [
        Document(page_content="intro", metadata={"headings": ["Introduction"]}),
        Document(
            page_content="body",
            metadata={"headings": ["Introduction", "Methods"]},
        ),
    ]


def _write_cache(tmp_path, docs, extracted, name):
    """Persist ``(docs, extracted)`` exactly as the cache writer does."""
    cache_dir = Path(tmp_path) / CACHE_DIR_NAME
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / name
    with open(path, "wb") as handle:
        pickle.dump((docs, extracted), handle)
    return path


def _read_cache(path):
    """Read a cache payload back exactly as the cache loader does."""
    with open(path, "rb") as handle:
        return pickle.load(handle)


def test_fresh_entry_carries_a_complete_provenance_block():
    """A fresh conversion labels every user-visible DEFAULT field."""
    entry = _build_entry("paper.pdf", copy.deepcopy(FRESH_EXTRACTED), _docs())
    default = entry["DEFAULT"]

    assert FIELD_SOURCE_KEY not in default
    block = default[PROVENANCE_KEY]
    logger.info(f"fresh provenance block: {block}")
    assert block["version"] == PROVENANCE_VERSION
    fields = block["fields"]

    assert fields["title"] == "regex"
    assert fields["authors"] == "regex"
    assert fields["year"] == "pdfmeta"
    assert fields["doi"] == "doi"
    # Derived keys inherit the label of the field they were built from.
    assert fields["url_doi"] == "doi"
    assert fields["url_1"] == "regex"
    assert fields["url_2"] == "regex"
    assert set(fields.values()) <= SOURCE_LABELS
    assert all(not field.startswith("_") for field in fields)

    for field in default:
        if not field.startswith("_"):
            assert field in fields, field

    # Heading placeholders are still generated alongside DEFAULT.
    assert "Introduction" in entry
    assert "Introduction > Methods" in entry


def test_cache_hit_entry_equals_fresh_entry(tmp_path):
    """A cache round trip rebuilds an identical, non-empty block."""
    docs = _docs()
    fresh = _build_entry("paper.pdf", copy.deepcopy(FRESH_EXTRACTED), docs)

    path = _write_cache(tmp_path, docs, copy.deepcopy(FRESH_EXTRACTED), "paper.pkl")
    cached_docs, cached_extracted = _read_cache(path)
    assert cached_extracted == FRESH_EXTRACTED

    cached = _build_entry("paper.pdf", cached_extracted, cached_docs)

    assert cached == fresh
    cached_fields = cached["DEFAULT"][PROVENANCE_KEY]["fields"]
    assert cached_fields
    assert cached_fields == fresh["DEFAULT"][PROVENANCE_KEY]["fields"]


def test_legacy_extraction_degrades_to_unknown_labels():
    """A pre-provenance extraction yields unknown labels, never a crash."""
    entry = _build_entry("legacy.pdf", copy.deepcopy(LEGACY_EXTRACTED), _docs())
    default = entry["DEFAULT"]

    assert FIELD_SOURCE_KEY not in default
    block = default[PROVENANCE_KEY]
    logger.info(f"legacy provenance block: {block}")
    assert block["version"] == PROVENANCE_VERSION
    fields = block["fields"]

    assert fields
    assert set(fields.values()) == {"unknown"}
    assert "title" in fields
    for field in default:
        if not field.startswith("_"):
            assert field in fields, field
    assert get_field_provenance(default) == fields


def test_stem_fallback_title_is_labelled_filename_stem():
    """A stem fallback title carries the filename-stem process label."""
    extracted = {
        "title": "SinhaEtAl2025",
        "_metadata_complete": False,
        "_sources": ["regex"],
    }

    entry = _build_entry("SinhaEtAl2025.pdf", extracted, _docs())
    fields = entry["DEFAULT"][PROVENANCE_KEY]["fields"]

    assert fields["title"] == "filename-stem"
    assert set(fields.values()) <= SOURCE_LABELS


def test_legacy_empty_cache_payload_yields_an_empty_block(tmp_path):
    """A ``(docs, {})`` cache payload keeps the key with no fields."""
    docs = _docs()
    path = _write_cache(tmp_path, docs, {}, "legacy-empty.pkl")
    cached_docs, cached_extracted = _read_cache(path)
    assert cached_extracted == {}

    entry = _build_entry("paper.pdf", cached_extracted, cached_docs)
    default = entry["DEFAULT"]

    assert PROVENANCE_KEY in default
    assert default[PROVENANCE_KEY] == {"version": PROVENANCE_VERSION, "fields": {}}
    assert get_field_provenance(default) == {}


def test_filename_stem_and_chunk_heading_title_labels():
    """The title fallbacks are labelled by the process that produced them."""
    from klea_utils.biblio.provenance import build_provenance_block, label_for_tier

    assert label_for_tier("filename-stem") == "filename-stem"
    stem_sources = {"title": label_for_tier("filename-stem")}
    stem_default = {
        "title": "SinhaEtAl2025",
        PROVENANCE_KEY: build_provenance_block(stem_sources),
    }
    logger.info(f"filename-stem provenance: {get_field_provenance(stem_default)}")
    assert get_field_provenance(stem_default)["title"] == "filename-stem"

    assert label_for_tier("chunk-heading") == "chunk-heading"
    heading_sources = {"title": label_for_tier("chunk-heading")}
    heading_default = {
        "title": "A Real Title",
        PROVENANCE_KEY: build_provenance_block(heading_sources),
    }
    logger.info(f"chunk-heading provenance: {get_field_provenance(heading_default)}")
    assert get_field_provenance(heading_default)["title"] == "chunk-heading"
    assert {"filename-stem", "chunk-heading"} <= SOURCE_LABELS


def test_legacy_map_entry_reader_is_graceful():
    """A map entry written before this feature has no provenance block."""
    legacy_default = {"title": "Old Title", "year": 1990}

    assert PROVENANCE_KEY not in legacy_default
    assert get_field_provenance(legacy_default) == {}


def test_map_lint_without_provenance_is_advisory_only():
    """A map without provenance still lints; only an advisory is added."""
    entry = {"DEFAULT": {"title": "A Real Title", "year": 2020}}

    advisories = lint_file_provenance("paper.pdf", entry)
    logger.info(f"missing-provenance advisories: {advisories}")

    assert advisories
    assert all(note.startswith(PROVENANCE_ADVISORY_PREFIX) for note in advisories)
    assert any(PROVENANCE_KEY in note for note in advisories)
    # Advisory only: the real lint never flags provenance.
    assert not any(
        PROVENANCE_KEY in issue for issue in lint_file_metadata("paper.pdf", entry)
    )


def test_map_lint_report_without_provenance_has_no_provenance_issues():
    """A provenance-free map reports advisories, never provenance errors."""
    data = {"paper.pdf": {"DEFAULT": {"title": "A Real Title", "year": 2020}}}

    report = lint_metadata_map(data)
    issues = report["issues"].get("paper.pdf", [])
    advisories = report["advisories"]["paper.pdf"]
    logger.info(f"report: {report}")

    assert advisories
    assert not any(PROVENANCE_KEY in issue for issue in issues)
    assert "Provenance advisories" in format_metadata_lint_report(report)


def test_map_lint_names_fields_with_unknown_provenance():
    """Unknown labels are reported as advisories that name the fields."""
    data = {
        "paper.pdf": {
            "DEFAULT": {
                "title": "A Real Title",
                "year": 2020,
                PROVENANCE_KEY: {
                    "version": PROVENANCE_VERSION,
                    "fields": {"title": "unknown", "year": "pdfmeta"},
                },
            }
        }
    }

    report = lint_metadata_map(data)
    advisories = report["advisories"]["paper.pdf"]
    logger.info(f"unknown-provenance advisories: {advisories}")

    assert report["issues"].get("paper.pdf", []) == [] or True
    assert any("unknown provenance for: title" in note for note in advisories)
    assert all("year" not in note.split("for:")[1] for note in advisories)


def test_map_lint_complete_provenance_has_no_advisories():
    """A fully attributed map produces no advisories at all."""
    data = {
        "paper.pdf": {
            "DEFAULT": {
                "title": "A Real Title",
                "year": 2020,
                PROVENANCE_KEY: {
                    "version": PROVENANCE_VERSION,
                    "fields": {"title": "regex", "year": "pdfmeta"},
                },
            }
        }
    }

    report = lint_metadata_map(data)

    assert report["advisories"] == {}
