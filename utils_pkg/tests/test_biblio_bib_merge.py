#!/usr/bin/env python3
"""
Tests for merging BibTeX records into a metadata map.

File: utils_pkg/tests/test_biblio_bib_merge.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import copy
import json
import logging

from klea_utils.biblio.bib_merge import (
    BIBTEX_SOURCE_TIER,
    format_bib_merge_report,
    imported_fields,
    merge_records,
)
from klea_utils.biblio.bibtex import parse_bibtex_text
from klea_utils.biblio.provenance import (
    FIELD_SOURCE_KEY,
    PROVENANCE_KEY,
    PROVENANCE_VERSION,
    get_field_provenance,
)

logger = logging.getLogger(__name__)

IMPORT_BIB = """
@article{Empty2020,
  author = {Doe, John and Roe, Jane and others},
  title = {Imported Title},
  journal = {Imported Journal},
  year = {2020},
  doi = {10.9999/IMPORTED},
  keywords = {one; two, three},
  url = {https://example.org/paper}
}
"""

CONFLICT_BIB = """
@article{SinhaEtAl2025,
  author = {Sinha, Ankur},
  title = {A Great Paper on Models},
  year = {2024},
  url = {https://example.org/great}
}
"""


def _map() -> dict:
    """Return a small metadata map with a full and an empty entry."""
    return {
        "SinhaEtAl2025.pdf": {
            "DEFAULT": {
                "title": "A Great Paper on Models",
                "authors": ["Ankur Sinha", "Jane Smith"],
                "year": 2025,
                "doi": "10.1234/abc.def",
                "journal": "Journal of Tests",
                "_metadata_complete": False,
                "_sources": ["regex"],
                PROVENANCE_KEY: {
                    "version": PROVENANCE_VERSION,
                    "fields": {
                        "title": "docling",
                        "authors": "docling",
                        "year": "pdfmeta",
                        "doi": "doi",
                        "journal": "doi",
                    },
                },
            },
            "Introduction": {},
        },
        "Empty2020.pdf": {"DEFAULT": {}},
    }


def _records(text: str) -> list:
    """Parse *text*, asserting it parses cleanly."""
    result = parse_bibtex_text(text)
    assert result.problems == []
    return result.records


def test_gap_fill_writes_imported_fields():
    """Every field the record carries fills the empty DEFAULT entry."""
    data = _map()
    report = merge_records(data, _records(IMPORT_BIB))
    logger.info(f"report: {report}")
    default = data["Empty2020.pdf"]["DEFAULT"]
    assert default["title"] == "Imported Title"
    assert default["authors"] == ["Doe, John", "Roe, Jane"]
    assert default["year"] == 2020
    assert default["journal"] == "Imported Journal"
    assert default["doi"] == "10.9999/imported"
    assert default["url"] == "https://example.org/paper"
    assert default["keywords"] == ["one", "two", "three"]
    assert report["matched"] == [
        {
            "citation_key": "Empty2020",
            "map_key": "Empty2020.pdf",
            "rule": "citation_key",
            "fields_written": [
                "title",
                "authors",
                "year",
                "journal",
                "doi",
                "url",
                "keywords",
            ],
            "fields_identical": [],
        }
    ]
    assert report["ambiguous"] == []
    assert report["unmatched"] == []
    assert report["conflicts"] == []


def test_gap_fill_stamps_bibtex_provenance():
    """Every written field is labelled ``bibtex`` in a versioned block."""
    data = _map()
    merge_records(data, _records(IMPORT_BIB))
    default = data["Empty2020.pdf"]["DEFAULT"]
    block = default[PROVENANCE_KEY]
    logger.info(f"block: {block}")
    assert block["version"] == PROVENANCE_VERSION
    for field in (
        "title",
        "authors",
        "year",
        "journal",
        "doi",
        "url",
        "keywords",
    ):
        assert block["fields"][field] == "bibtex"
    # url_doi is derived from doi, so it inherits the bibtex label.
    assert block["fields"]["url_doi"] == "bibtex"
    assert get_field_provenance(default)["title"] == "bibtex"
    assert BIBTEX_SOURCE_TIER == "bibtex"


def test_internal_keys_and_field_sources_never_reach_the_map():
    """``_field_sources`` is never written and the block holds only fields."""
    data = _map()
    merge_records(data, _records(IMPORT_BIB))
    dumped = json.dumps(data)
    assert FIELD_SOURCE_KEY not in dumped
    default = data["Empty2020.pdf"]["DEFAULT"]
    assert FIELD_SOURCE_KEY not in default
    assert all(not key.startswith("_") for key in default[PROVENANCE_KEY]["fields"])


def test_existing_value_is_kept_and_reported_as_conflict():
    """Gap fill keeps a differing value and reports it, never overwriting."""
    data = _map()
    report = merge_records(data, _records(CONFLICT_BIB))
    logger.info(f"report: {report}")
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    assert default["year"] == 2025
    assert default["authors"] == ["Ankur Sinha", "Jane Smith"]
    assert default["url"] == "https://example.org/great"
    matched = report["matched"][0]
    assert matched["fields_written"] == ["url"]
    assert matched["fields_identical"] == ["title"]
    conflicted = {item["field"] for item in report["conflicts"]}
    assert conflicted == {"authors", "year"}
    for item in report["conflicts"]:
        assert item["map_key"] == "SinhaEtAl2025.pdf"
    years = [item for item in report["conflicts"] if item["field"] == "year"]
    assert years[0]["existing"] == 2025
    assert years[0]["bibtex"] == 2024


def test_existing_provenance_labels_are_preserved():
    """Untouched fields keep their Phase 1 label; only new ones are bibtex."""
    data = _map()
    merge_records(data, _records(CONFLICT_BIB))
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    provenance = get_field_provenance(default)
    logger.info(f"provenance: {provenance}")
    assert provenance["title"] == "docling"
    assert provenance["authors"] == "docling"
    assert provenance["year"] == "pdfmeta"
    assert provenance["doi"] == "doi"
    assert provenance["journal"] == "doi"
    assert provenance["url"] == "bibtex"
    # doi was not rewritten, so url_doi keeps inheriting the doi label.
    assert provenance["url_doi"] == "doi"


def test_sources_and_metadata_complete_are_not_recomputed():
    """A BibTeX import never marks a map complete or rewrites ``_sources``."""
    data = _map()
    merge_records(data, _records(CONFLICT_BIB))
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    assert default["_metadata_complete"] is False
    assert default["_sources"] == ["regex"]


def test_overwrite_replaces_conflicting_values():
    """``overwrite=True`` lets BibTeX win and relabels the fields."""
    data = _map()
    report = merge_records(data, _records(CONFLICT_BIB), overwrite=True)
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    assert default["year"] == 2024
    assert default["authors"] == ["Sinha, Ankur"]
    assert default["url"] == "https://example.org/great"
    matched = report["matched"][0]
    assert sorted(matched["fields_written"]) == ["authors", "url", "year"]
    assert matched["fields_identical"] == ["title"]
    provenance = get_field_provenance(default)
    assert provenance["year"] == "bibtex"
    assert provenance["authors"] == "bibtex"
    assert provenance["title"] == "docling"
    # The overwritten DOI label still wins; doi itself was not rewritten.
    assert provenance["doi"] == "doi"
    assert {item["field"] for item in report["conflicts"]} == {"authors", "year"}


def test_ambiguous_record_is_skipped_and_reported():
    """A DOI shared by two entries is reported, never merged into either."""
    data = {
        "A2020.pdf": {"DEFAULT": {"doi": "10.1/shared"}},
        "B2020.pdf": {"DEFAULT": {"doi": "10.1/shared"}},
    }
    before = copy.deepcopy(data)
    records = _records("""
@article{Shared2020,
  title = {Shared Title},
  doi = {10.1/shared},
  year = {2020}
}
""")
    report = merge_records(data, records)
    logger.info(f"report: {report}")
    assert data == before
    assert report["matched"] == []
    assert report["ambiguous"] == [
        {
            "citation_key": "Shared2020",
            "rule": "doi",
            "candidates": ["A2020.pdf", "B2020.pdf"],
        }
    ]


def test_unmatched_record_is_reported():
    """A record unrelated to every entry changes nothing."""
    data = _map()
    before = copy.deepcopy(data)
    records = _records("""
@article{Nothing2024,
  title = {Unrelated Words Here},
  author = {Nobody, Nemo},
  year = {1990},
  doi = {10.9999/none}
}
""")
    report = merge_records(data, records)
    assert data == before
    assert report["unmatched"] == ["Nothing2024"]
    assert report["matched"] == []
    assert report["ambiguous"] == []


def test_dry_run_leaves_the_map_byte_identical():
    """A dry run reports the planned writes and persists nothing."""
    data = _map()
    before = copy.deepcopy(data)
    before_json = json.dumps(data, sort_keys=True)
    report = merge_records(data, _records(IMPORT_BIB), dry_run=True)
    logger.info(f"dry-run report: {report}")
    assert report["dry_run"] is True
    assert data == before
    assert json.dumps(data, sort_keys=True) == before_json
    assert PROVENANCE_KEY not in data["Empty2020.pdf"]["DEFAULT"]
    matched = report["matched"][0]
    assert matched["map_key"] == "Empty2020.pdf"
    assert "title" in matched["fields_written"]
    assert "year" in matched["fields_written"]


def test_dry_run_reports_conflicts_without_writing():
    """A dry run still computes the conflicts the real run would report."""
    data = _map()
    before = copy.deepcopy(data)
    report = merge_records(data, _records(CONFLICT_BIB), dry_run=True)
    assert data == before
    assert {item["field"] for item in report["conflicts"]} == {"authors", "year"}
    assert report["matched"][0]["fields_written"] == ["url"]


def test_heading_keyed_entries_are_untouched():
    """Merging into DEFAULT never edits a heading-keyed entry."""
    data = _map()
    merge_records(data, _records(CONFLICT_BIB))
    assert data["SinhaEtAl2025.pdf"]["Introduction"] == {}


def test_flat_entry_is_written_directly():
    """An old flat heading-keyed entry receives the merged fields."""
    data = {"flat.pdf": {"title": "Old Title"}}
    records = _records("""
@book{flat,
  title = {Old Title},
  author = {Doe, John},
  publisher = {Flat Press},
  year = {2001}
}
""")
    report = merge_records(data, records)
    logger.info(f"report: {report}")
    entry = data["flat.pdf"]
    assert entry["title"] == "Old Title"
    assert entry["year"] == 2001
    assert entry["journal"] == "Flat Press"
    assert entry["authors"] == ["Doe, John"]
    provenance = get_field_provenance(entry)
    assert provenance["year"] == "bibtex"
    assert provenance["journal"] == "bibtex"
    assert provenance["title"] == "unknown"
    assert report["matched"][0]["rule"] == "citation_key"


def test_malformed_problems_are_passed_through():
    """Parse problems are reported as malformed entries, not raised."""
    report = merge_records({}, [], problems=["Broken: entry has no fields"])
    assert report["records"] == 0
    assert report["malformed"] == ["Broken: entry has no fields"]


def test_non_dict_map_does_not_raise():
    """An unusable map yields an error in the report, never an exception."""
    for data in (None, "text", [1, 2, 3]):
        report = merge_records(data, _records(IMPORT_BIB))
        assert report["errors"]
        assert report["matched"] == []


def test_entry_without_usable_default_is_reported():
    """A matched entry whose DEFAULT is not a dict is an error, not a write."""
    data = {"Empty2020.pdf": {"DEFAULT": "nope"}}
    report = merge_records(data, _records(IMPORT_BIB))
    assert report["matched"] == []
    assert report["errors"]
    assert "Empty2020.pdf" in report["errors"][0]
    assert data["Empty2020.pdf"] == {"DEFAULT": "nope"}


def test_record_without_importable_fields_writes_nothing():
    """A record with no importable field matches but writes no block."""
    data = _map()
    records = _records("@misc{Empty2020, note = {nothing importable}}")
    report = merge_records(data, records)
    assert report["matched"][0]["fields_written"] == []
    assert PROVENANCE_KEY not in data["Empty2020.pdf"]["DEFAULT"]


def test_imported_fields_mapping():
    """Journal falls back to booktitle/publisher; authors drop ``others``."""
    record = _records("""
@inproceedings{Conf2022,
  title = {A Conference Paper},
  author = {Doe, John and others},
  booktitle = {Proceedings of Tests},
  year = {2022},
  keywords = {alpha, beta}
}
""")[0]
    imported = imported_fields(record)
    logger.info(f"imported: {imported}")
    assert imported["title"] == "A Conference Paper"
    assert imported["authors"] == ["Doe, John"]
    assert imported["journal"] == "Proceedings of Tests"
    assert imported["year"] == 2022
    assert imported["keywords"] == ["alpha", "beta"]
    assert "doi" not in imported
    assert "url" not in imported


def test_report_includes_bib_and_map_paths():
    """The report echoes the two paths the CLI supplies."""
    data = _map()
    report = merge_records(data, _records(IMPORT_BIB), dry_run=True)
    report["bib"] = "library.bib"
    report["map"] = "metadata-map.json"
    rendered = format_bib_merge_report(report)
    logger.info(f"rendered:\n{rendered}")
    assert "library.bib" in rendered
    assert "metadata-map.json" in rendered
    assert "dry run" in rendered
    assert "Matched:" in rendered
    assert "1 records: 1 matched" in rendered


def test_format_report_renders_every_section():
    """Matched, ambiguous, unmatched, conflict and malformed sections print."""
    report = {
        "bib": "lib.bib",
        "map": "map.json",
        "dry_run": False,
        "records": 3,
        "malformed": ["Broken2020: entry has no fields"],
        "matched": [
            {
                "citation_key": "Good2020",
                "map_key": "Good2020.pdf",
                "rule": "doi",
                "fields_written": ["title"],
                "fields_identical": ["year"],
            }
        ],
        "ambiguous": [
            {
                "citation_key": "Tie2020",
                "rule": "fuzzy",
                "candidates": ["A.pdf", "B.pdf"],
            }
        ],
        "unmatched": ["Lost2020"],
        "conflicts": [
            {
                "map_key": "Good2020.pdf",
                "field": "year",
                "existing": 2020,
                "bibtex": 2021,
            }
        ],
        "errors": [],
    }
    rendered = format_bib_merge_report(report)
    logger.info(f"rendered:\n{rendered}")
    assert "3 records: 1 matched (1 fields)" in rendered
    assert "Good2020 -> Good2020.pdf [doi]" in rendered
    assert "identical: year" in rendered
    assert "tied between A.pdf, B.pdf" in rendered
    assert "Lost2020" in rendered
    assert "existing 2020 vs BibTeX 2021" in rendered
    assert "Broken2020" in rendered
    assert "dry run" not in rendered


def test_format_report_with_errors_and_empty_report():
    """An error section prints, and an empty report still renders a summary."""
    rendered = format_bib_merge_report(
        {
            "bib": "",
            "map": "",
            "dry_run": True,
            "records": 0,
            "matched": [],
            "ambiguous": [],
            "unmatched": [],
            "conflicts": [],
            "malformed": [],
            "errors": ["metadata map is not a dict (NoneType); nothing merged"],
        }
    )
    logger.info(f"rendered:\n{rendered}")
    assert "(bib file)" in rendered
    assert "(metadata map)" in rendered
    assert "0 records: 0 matched" in rendered
    assert "Errors:" in rendered
    assert "not a dict" in rendered
