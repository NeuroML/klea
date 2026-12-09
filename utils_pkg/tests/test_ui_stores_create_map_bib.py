#!/usr/bin/env python3
"""
Tests for the ``klea-stores-create map-bib`` CLI command.

File: utils_pkg/tests/test_ui_stores_create_map_bib.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import logging

from klea_utils.biblio.provenance import PROVENANCE_KEY
from klea_utils.ui.stores_create import app
from typer.testing import CliRunner

logger = logging.getLogger(__name__)

runner = CliRunner()

MAP = {
    "SinhaEtAl2025.pdf": {
        "DEFAULT": {
            "title": "A Great Paper on Models",
            "authors": ["Ankur Sinha", "Jane Smith"],
            "year": 2025,
            "doi": "10.1234/abc.def",
        },
        "Introduction": {},
    },
    "Empty2020.pdf": {"DEFAULT": {}},
}

BIB = """
@article{Empty2020,
  author = {Doe, John and Roe, Jane},
  title = {Imported Title},
  journal = {Imported Journal},
  year = {2020},
  doi = {10.9999/imported}
}
"""

CONFLICT_BIB = """
@article{SinhaEtAl2025,
  author = {Sinha, Ankur},
  title = {A Great Paper on Models},
  year = {2024}
}
"""

AMBIGUOUS_MAP = {
    "Empty2020.pdf": {"DEFAULT": {}},
    "A2020.pdf": {"DEFAULT": {"doi": "10.1/shared"}},
    "B2020.pdf": {"DEFAULT": {"doi": "10.1/shared"}},
}

AMBIGUOUS_BIB = """
@article{Empty2020,
  title = {Imported Title},
  year = {2020}
}
@article{Shared2020,
  title = {Shared Title},
  doi = {10.1/shared},
  year = {2020}
}
"""


def _write_inputs(tmp_path, bib_text=BIB, map_data=None, template=False):
    """Write a source directory holding a map plus a `.bib` file."""
    source = tmp_path / "sources"
    source.mkdir(exist_ok=True)
    data = MAP if map_data is None else map_data
    if template:
        map_file = source / ".klea-cache" / "metadata-map.template.json"
        map_file.parent.mkdir(parents=True, exist_ok=True)
    else:
        map_file = source / "metadata-map.json"
    map_file.write_text(json.dumps(data, indent=4), encoding="utf-8")
    bib_file = tmp_path / "library.bib"
    bib_file.write_text(bib_text, encoding="utf-8")
    return source, map_file, bib_file


def test_map_bib_is_listed_in_help():
    """``--help`` lists the command and exits 0."""
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "map-bib" in result.stdout


def test_map_bib_merges_a_record_into_the_map(tmp_path):
    """A matched record fills the empty DEFAULT and is labelled bibtex."""
    source, map_file, bib_file = _write_inputs(tmp_path)
    result = runner.invoke(
        app,
        ["map-bib", str(bib_file), str(source), "--metadata-map", str(map_file)],
    )
    logger.info(result.stdout)
    assert result.exit_code == 0, result.stdout
    assert "Matched:" in result.stdout
    data = json.loads(map_file.read_text(encoding="utf-8"))
    default = data["Empty2020.pdf"]["DEFAULT"]
    assert default["title"] == "Imported Title"
    assert default["authors"] == ["Doe, John", "Roe, Jane"]
    assert default["year"] == 2020
    assert default["journal"] == "Imported Journal"
    assert default[PROVENANCE_KEY]["fields"]["title"] == "bibtex"
    # Heading-keyed entries stay untouched (DEFAULT-only writes).
    assert data["SinhaEtAl2025.pdf"]["Introduction"] == {}


def test_map_bib_resolves_the_template_in_the_cache_dir(tmp_path):
    """Without --metadata-map the cache template is used."""
    source, map_file, bib_file = _write_inputs(tmp_path, template=True)
    result = runner.invoke(app, ["map-bib", str(bib_file), str(source)])
    assert result.exit_code == 0, result.stdout
    data = json.loads(map_file.read_text(encoding="utf-8"))
    assert data["Empty2020.pdf"]["DEFAULT"]["title"] == "Imported Title"


def test_map_bib_reports_conflicts_without_overwriting(tmp_path):
    """A differing existing value is reported and kept by default."""
    source, map_file, bib_file = _write_inputs(tmp_path, bib_text=CONFLICT_BIB)
    result = runner.invoke(
        app,
        ["map-bib", str(bib_file), str(source), "--metadata-map", str(map_file)],
    )
    assert result.exit_code == 0, result.stdout
    assert "Conflicts (existing value differs):" in result.stdout
    assert "existing 2025 vs BibTeX 2024" in result.stdout
    data = json.loads(map_file.read_text(encoding="utf-8"))
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    assert default["year"] == 2025
    assert default["authors"] == ["Ankur Sinha", "Jane Smith"]


def test_map_bib_overwrite_applies_the_bibtex_value(tmp_path):
    """``--overwrite`` lets BibTeX win and relabels the field."""
    source, map_file, bib_file = _write_inputs(tmp_path, bib_text=CONFLICT_BIB)
    result = runner.invoke(
        app,
        [
            "map-bib",
            str(bib_file),
            str(source),
            "--metadata-map",
            str(map_file),
            "--overwrite",
        ],
    )
    assert result.exit_code == 0, result.stdout
    data = json.loads(map_file.read_text(encoding="utf-8"))
    default = data["SinhaEtAl2025.pdf"]["DEFAULT"]
    assert default["year"] == 2024
    assert default["authors"] == ["Sinha, Ankur"]
    assert default[PROVENANCE_KEY]["fields"]["year"] == "bibtex"


def test_map_bib_skips_ambiguous_records_and_reports_them(tmp_path):
    """A tied match is reported and skipped; the rest still merge."""
    source, map_file, bib_file = _write_inputs(
        tmp_path, bib_text=AMBIGUOUS_BIB, map_data=AMBIGUOUS_MAP
    )
    result = runner.invoke(
        app,
        ["map-bib", str(bib_file), str(source), "--metadata-map", str(map_file)],
    )
    logger.info(result.stdout)
    assert result.exit_code == 0, result.stdout
    assert "Ambiguous (skipped, never guessed):" in result.stdout
    assert "Shared2020" in result.stdout
    assert "A2020.pdf, B2020.pdf" in result.stdout
    data = json.loads(map_file.read_text(encoding="utf-8"))
    assert data["A2020.pdf"]["DEFAULT"] == {"doi": "10.1/shared"}
    assert data["Empty2020.pdf"]["DEFAULT"]["title"] == "Imported Title"


def test_map_bib_dry_run_leaves_the_map_untouched(tmp_path):
    """``--dry-run`` reports the plan and leaves the file byte-identical."""
    source, map_file, bib_file = _write_inputs(tmp_path)
    before = map_file.read_bytes()
    result = runner.invoke(
        app,
        [
            "map-bib",
            str(bib_file),
            str(source),
            "--metadata-map",
            str(map_file),
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert "(dry run: nothing was written)" in result.stdout
    assert map_file.read_bytes() == before


def test_map_bib_writes_the_report_file(tmp_path):
    """``--report`` also writes the rendered report to a file."""
    source, map_file, bib_file = _write_inputs(tmp_path)
    report_file = tmp_path / "reports" / "merge.txt"
    result = runner.invoke(
        app,
        [
            "map-bib",
            str(bib_file),
            str(source),
            "--metadata-map",
            str(map_file),
            "--report",
            str(report_file),
        ],
    )
    assert result.exit_code == 0, result.stdout
    assert report_file.is_file()
    assert "Matched:" in report_file.read_text(encoding="utf-8")


def test_map_bib_missing_bib_file_fails(tmp_path):
    """A missing ``.bib`` file exits non-zero."""
    source, _map_file, _bib_file = _write_inputs(tmp_path)
    result = runner.invoke(app, ["map-bib", str(tmp_path / "absent.bib"), str(source)])
    assert result.exit_code == 1


def test_map_bib_missing_map_fails(tmp_path):
    """A missing metadata map exits non-zero."""
    source, map_file, bib_file = _write_inputs(tmp_path)
    map_file.unlink()
    result = runner.invoke(
        app,
        ["map-bib", str(bib_file), str(source), "--metadata-map", str(map_file)],
    )
    assert result.exit_code == 1
