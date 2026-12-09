#!/usr/bin/env python3
"""
Tests for the tolerant BibTeX parser.

File: utils_pkg/tests/test_biblio_bibtex.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging

import pytest
from klea_utils.biblio.bibtex import (
    BibtexParseResult,
    BibtexRecord,
    parse_bibtex_file,
    parse_bibtex_text,
)

logger = logging.getLogger(__name__)

WELL_FORMED_BIB = """
@article{Sinha2025,
  author = {Sinha, Ankur and Smith, Jane},
  title = {A {Great} Paper on Models},
  journal = {Journal of Tests},
  year = {2025},
  doi = {https://doi.org/10.1234/ABC.Def},
  file = {Full Text PDF:files/1234/Sinha et al. - 2025 - A Great Paper.pdf:application/pdf}
}
"""


def test_parse_well_formed_entry():
    """A complete entry yields every normalised field."""
    result = parse_bibtex_text(WELL_FORMED_BIB)
    logger.info(f"result: {result}")
    assert isinstance(result, BibtexParseResult)
    assert result.problems == []
    assert len(result.records) == 1
    record = result.records[0]
    assert isinstance(record, BibtexRecord)
    assert record.citation_key == "Sinha2025"
    assert record.entry_type == "article"
    assert record.doi == "10.1234/abc.def"
    assert record.title == "A Great Paper on Models"
    assert record.first_author == "Sinha"
    assert record.year == 2025
    assert record.file_basenames == ["Sinha et al. - 2025 - A Great Paper.pdf"]
    assert record.fields["journal"] == "Journal of Tests"
    assert record.fields["file"].startswith("Full Text PDF:")


def test_parse_multiple_entries():
    """Every entry in the file is parsed, in order."""
    text = """
@article{First2020,
  title = {First},
  year = 2020
}
@book{Second2021,
  title = {Second},
  year = 2021
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    assert [record.citation_key for record in result.records] == [
        "First2020",
        "Second2021",
    ]
    assert [record.entry_type for record in result.records] == ["article", "book"]
    assert [record.year for record in result.records] == [2020, 2021]


def test_missing_optional_fields_are_none():
    """Absent fields become ``None`` (or empty lists), never errors."""
    text = """
@misc{Minimal2022,
  title = {Only a title}
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    record = result.records[0]
    assert record.title == "Only a title"
    assert record.doi is None
    assert record.first_author is None
    assert record.year is None
    assert record.file_basenames == []
    assert record.fields == {"title": "Only a title"}


def test_quoted_and_bare_values():
    """Quoted, bare and ``Last, First`` author forms all parse."""
    text = """
@inproceedings{Bare2018,
  title = "Quoted title",
  author = "Last, First",
  year = 2018,
  booktitle = Conference,
  doi = 10.5555/BARE
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    record = result.records[0]
    assert record.title == "Quoted title"
    assert record.first_author == "Last"
    assert record.year == 2018
    assert record.fields["booktitle"] == "Conference"
    assert record.doi == "10.5555/bare"


def test_latex_markup_is_reduced_to_text():
    """Grouping braces, escapes and commands are stripped from text fields."""
    text = """
@article{Latex2023,
  title = {An \\emph{Emphasised} {Title} \\& More},
  author = {M{\"u}ller, Anna},
  year = 2023
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    record = result.records[0]
    assert record.title is not None
    assert record.first_author is not None
    assert "Emphasised" in record.title
    assert "{" not in record.title
    assert "}" not in record.title
    assert "&" in record.title
    assert record.first_author.startswith("M")


def test_multiple_file_attachments_are_split():
    """Colon- and semicolon-separated ``file`` values yield every basename."""
    text = """
@book{Braced2020,
  title = {Braced form},
  author = {Doe, John},
  year = 2020,
  file = {/tmp/library/A.pdf:/tmp/library/B.pdf:application/pdf}
}
@book{Semicolon2021,
  title = {Semicolon form},
  author = {Roe, Jane},
  year = 2021,
  file = {/tmp/library/C.pdf;/tmp/library/D.pdf}
}
@book{JabRef2022,
  title = {JabRef form},
  year = 2022,
  file = {:E.pdf:PDF;:F.pdf:PDF}
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    assert len(result.records) == 3
    braced, semicolon, jabref = result.records
    assert braced.file_basenames == ["A.pdf", "B.pdf"]
    assert semicolon.file_basenames == ["C.pdf", "D.pdf"]
    assert jabref.file_basenames == ["E.pdf", "F.pdf"]


def test_windows_file_path_basename():
    """A Windows drive-letter path keeps its backslashes and its basename."""
    text = r"""
@misc{Win2019,
  title = {Windows path},
  year = 2019,
  file = {C:\Users\me\Paper.pdf:PDF}
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    record = result.records[0]
    assert record.file_basenames == ["Paper.pdf"]
    assert "\\" in record.fields["file"]


def test_comments_and_string_blocks_are_skipped():
    """``@comment``, ``@preamble`` and ``@string`` are not records."""
    text = """
@comment{This is ignored}
@preamble{"\\noop"}
@string{klea = "Klea"}
@article{Real2024,
  title = {Real entry},
  year = 2024
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    assert [record.citation_key for record in result.records] == ["Real2024"]


def test_at_sign_inside_a_value_does_not_split_entries():
    """An ``@`` inside a field value never starts a new entry."""
    text = """
@article{Mail2023,
  title = {Contact me @ home},
  year = 2023
}
@article{Other2023,
  title = {Second},
  year = 2023
}
"""
    result = parse_bibtex_text(text)
    assert result.problems == []
    assert [record.citation_key for record in result.records] == [
        "Mail2023",
        "Other2023",
    ]


def test_malformed_entries_are_collected_not_raised():
    """Broken entries are reported in ``problems``; good ones still parse."""
    text = """
@misc{GoodKey,title = {No key}}
@misc{,title = {Empty key}}
@misc{OddField,title = {Kept},nonsense}
"""
    result = parse_bibtex_text(text)
    logger.info(f"problems: {result.problems}")
    assert "GoodKey" in [record.citation_key for record in result.records]
    # Whichever form the breakage takes -- a block bibtexparser aborts or an
    # entry it parses with an empty key -- it is reported, never raised, and
    # the well-formed entry beside it is still imported.
    assert any(
        "citation key" in problem or "could not be parsed" in problem
        for problem in result.problems
    )


def test_entry_without_fields_is_reported():
    """An entry with no fields is a problem, and is not a record."""
    text = """
@misc{GoodKey,title = {No key}}
@misc{NoFields}
"""
    result = parse_bibtex_text(text)
    logger.info(f"problems: {result.problems}")
    assert [record.citation_key for record in result.records] == ["GoodKey"]
    assert len(result.problems) == 1
    assert "no fields" in result.problems[0]


def test_unterminated_entry_is_reported():
    """A truncated final entry is a failed block, reported not raised."""
    text = """
@article{Sinha2025,
  title = {Never closed}
"""
    result = parse_bibtex_text(text)
    assert result.records == []
    assert len(result.problems) == 1
    assert "block" in result.problems[0]
    assert "could not be parsed" in result.problems[0]


def test_non_bibtex_text_yields_nothing():
    """Empty and unrelated text parse to an empty, problem-free result."""
    for text in ("", "just some prose", "{no at sign here}", "ping @ someone"):
        result = parse_bibtex_text(text)
        assert result.records == []
        assert result.problems == []


def test_parse_bibtex_file(tmp_path):
    """A ``.bib`` file is read and parsed from disk."""
    bib = tmp_path / "library.bib"
    bib.write_text(WELL_FORMED_BIB, encoding="utf-8")
    result = parse_bibtex_file(bib)
    assert result.problems == []
    assert len(result.records) == 1
    assert result.records[0].citation_key == "Sinha2025"


def test_parse_bibtex_file_missing_raises(tmp_path):
    """A missing file raises ``FileNotFoundError`` for the CLI to report."""
    with pytest.raises(FileNotFoundError):
        parse_bibtex_file(tmp_path / "absent.bib")
