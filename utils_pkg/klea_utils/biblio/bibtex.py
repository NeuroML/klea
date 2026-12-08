#!/usr/bin/env python3
"""
Tolerant BibTeX parsing for metadata-map imports.

Reads a ``.bib`` file into :class:`BibtexRecord` objects without pulling in a
BibTeX library -- no BibTeX package is a declared dependency, so the parser
here is deliberately small and forgiving.  It keeps only what the ``map-bib``
merge needs: citation key, entry type, DOI, title, first-author family name,
year, and the ``file`` attachment basenames.  Anything it cannot parse is
collected in :attr:`BibtexParseResult.problems` instead of raising, so one
broken entry never aborts a whole import; only a missing or unreadable file
raises, for the CLI to report.

See ADR-0065 (Phase 2, ``map-bib``).

File: klea_utils/biblio/bibtex.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from .normalize import normalize_doi

logger = logging.getLogger(__name__)

__all__ = [
    "BibtexParseResult",
    "BibtexRecord",
    "parse_bibtex_file",
    "parse_bibtex_text",
]

#: An entry header: ``@type{`` or ``@type(``, with optional whitespace.
_ENTRY_HEAD_RE = re.compile(r"@\s*([A-Za-z][A-Za-z0-9_-]*)\s*([{(])")

#: Entry types that carry no bibliography record and are skipped silently.
_SKIP_ENTRY_TYPES = frozenset({"comment", "preamble", "string"})

#: Fields kept verbatim: LaTeX cleanup would mangle Windows paths.
_RAW_FIELDS = frozenset({"file"})

#: A four-digit publication year inside a ``year`` or ``date`` field.
_YEAR_RE = re.compile(r"(\d{4})")

#: An attachment path, recognised by extension (Zotero/JabRef/Better BibTeX).
_DOC_EXT_RE = re.compile(
    r"\.(?:pdf|ps|eps|djvu|epub|html?|txt|docx?|odt)$",
    re.IGNORECASE,
)

#: Authors in a BibTeX ``author`` field are separated by `` and ``.
_AUTHOR_SPLIT_RE = re.compile(r"\s+and\s+", re.IGNORECASE)

#: LaTeX escapes whose escaped character is the one to keep.
_LATEX_ESCAPES = {
    r"\&": "&",
    r"\%": "%",
    r"\_": "_",
    r"\$": "$",
    r"\#": "#",
    r"\{": "{",
    r"\}": "}",
}

#: A LaTeX accent command (``\'e``, ``\"u``, ``\~{n}``) and its letter.
_LATEX_ACCENT_RE = re.compile(r"\\[\"'`^~=.]\s*\{?\s*([A-Za-z])\s*\}?")

#: A LaTeX command name (``\emph``, ``\textit``); its argument is kept.
_LATEX_COMMAND_RE = re.compile(r"\\[A-Za-z]+\s*")

#: Any leftover escape (e.g. ``\,``) keeps its escaped character.
_LATEX_ESCAPE_RE = re.compile(r"\\(.)")


@dataclass
class BibtexRecord:
    """One normalised BibTeX entry.

    Only the fields the ``map-bib`` merge matches or writes are modelled;
    every parsed field is also kept verbatim in :attr:`fields` so the merge
    can import values this class does not name.

    :param citation_key: Key after the entry type (e.g. ``Sinha2025``)
    :param entry_type: Lowercased entry type (e.g. ``article``)
    :param doi: Normalised, lowercased DOI, or ``None``
    :param title: Title with LaTeX markup removed, or ``None``
    :param first_author: Family name of the first author, or ``None``
    :param year: Four-digit year parsed from ``year``/``date``, or ``None``
    :param file_basenames: Basenames of every attachment in ``file``
    :param fields: All parsed ``{field: value}`` pairs, keys lowercased
    """

    citation_key: str
    entry_type: str
    doi: str | None = None
    title: str | None = None
    first_author: str | None = None
    year: int | None = None
    file_basenames: list[str] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)


@dataclass
class BibtexParseResult:
    """The outcome of parsing a BibTeX source.

    :param records: Records that parsed cleanly enough to be used
    :param problems: Human-readable notes about entries that were skipped
    """

    records: list[BibtexRecord] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _split_top_level(text: str, separator: str) -> list[str]:
    """Split *text* on *separator*, ignoring braced or quoted regions.

    Used both to split an entry body into fields (separator ``,``) and to
    join BibTeX ``#`` concatenations (separator ``#``).

    :param text: Text to split
    :param separator: Single separator character
    :returns: The split pieces, in order
    """
    pieces: list[str] = []
    current: list[str] = []
    depth = 0
    in_quote = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            current.append(text[index : index + 2])
            index += 2
            continue
        if char == '"' and depth == 0:
            in_quote = not in_quote
            current.append(char)
        elif char == "{":
            depth += 1
            current.append(char)
        elif char == "}":
            depth = max(0, depth - 1)
            current.append(char)
        elif char == separator and depth == 0 and not in_quote:
            pieces.append("".join(current))
            current = []
        else:
            current.append(char)
        index += 1
    pieces.append("".join(current))
    return pieces


def _strip_wrappers(piece: str) -> str:
    """Strip one layer of ``{}`` or ``""`` wrapping *piece*.

    Braces are only stripped when the first ``{`` matches the last ``}``, so
    a value like ``{a} and {b}`` is left intact.

    :param piece: A single BibTeX value (or concatenation piece)
    :returns: The value without its outer delimiters
    """
    text = piece.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    if len(text) < 2 or text[0] != "{" or text[-1] != "}":
        return text
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                if index == len(text) - 1:
                    return text[1:-1]
                return text
        index += 1
    return text


def _latex_to_text(value: str) -> str:
    """Return *value* with BibTeX/LaTeX markup reduced to plain text.

    Common escapes (``\\&``, ``\\%``, ...) are unescaped, ``~`` becomes a
    space, command names (``\\emph``) are dropped while their braced argument
    is kept, accents keep their letter, and grouping braces are removed last.
    Command removal therefore happens *before* braces are stripped -- otherwise
    ``\\emph{Emphasised}`` would lose the word the command decorates.  The
    result is deliberately coarse: the merge only needs comparable text, not
    typeset fidelity.

    :param value: Raw field value
    :returns: Plain-text rendering
    """
    text = value
    for escaped, plain in _LATEX_ESCAPES.items():
        text = text.replace(escaped, plain)
    text = text.replace("~", " ")
    # Drop command names only: the braced argument that follows stays.
    text = _LATEX_COMMAND_RE.sub("", text)
    # Accent commands (\'e, \"u, \~{n}) keep the letter they decorate.
    text = _LATEX_ACCENT_RE.sub(r"\1", text)
    # Any leftover escape keeps its escaped character.
    text = _LATEX_ESCAPE_RE.sub(r"\1", text)
    text = text.replace("{", "").replace("}", "")
    return re.sub(r"\s+", " ", text).strip()


def _parse_field(part: str) -> tuple[str, str] | None:
    """Parse one ``name = value`` body segment.

    :param part: A non-key body segment
    :returns: ``(lowercased name, value)``, or ``None`` when unparsable
    """
    name, separator, raw = part.partition("=")
    name = name.strip().lower()
    if not separator or not name:
        return None
    joined = "".join(
        _strip_wrappers(piece) for piece in _split_top_level(raw.strip(), "#")
    )
    value = joined.strip()
    if name in _RAW_FIELDS:
        return name, value
    return name, _latex_to_text(value)


def _find_body_end(
    text: str, start: int, opener: str, closer: str
) -> tuple[int | None, int]:
    """Find where the entry body opened at *start* ends.

    :param text: Full BibTeX source
    :param start: Index just after the opening delimiter
    :param opener: ``"{"`` or ``"("``
    :param closer: ``"}"`` or ``")"``
    :returns: ``(end_index, next_index)``; ``end_index`` is ``None`` when the
        entry is not terminated
    """
    depth = 1 if opener == "{" else 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and closer == "}":
                return index, index + 1
        elif char == ")" and closer == ")" and depth <= 0:
            return index, index + 1
        index += 1
    return None, len(text)


def _first_author(value: str) -> str | None:
    """Return the family name of the first author in *value*.

    Handles both ``Family, Given`` and ``Given Family`` forms; the BibTeX
    ``and others`` marker simply ends the list.

    :param value: Parsed ``author`` field
    :returns: First author's family name, or ``None``
    """
    if not value:
        return None
    first = _AUTHOR_SPLIT_RE.split(value, maxsplit=1)[0].strip()
    if not first:
        return None
    if "," in first:
        family = first.split(",", 1)[0].strip()
    else:
        tokens = first.split()
        family = tokens[-1] if tokens else ""
    family = _latex_to_text(family)
    return family or None


def _year(fields: dict[str, str]) -> int | None:
    """Return the four-digit year from ``year`` or ``date``, if any."""
    for key in ("year", "date"):
        value = fields.get(key)
        if not value:
            continue
        match = _YEAR_RE.search(value)
        if match:
            return int(match.group(1))
    return None


def _file_basenames(value: str) -> list[str]:
    """Return the attachment basenames listed in a BibTeX ``file`` field.

    Zotero (``Full Text:files/12/Paper.pdf:application/pdf``), JabRef
    (``:Paper.pdf:PDF``) and Better BibTeX (``/a.pdf;/b.pdf``) forms are all
    handled: each ``;``-separated attachment is split on every ``:`` and any
    piece that ends in a document extension contributes its basename.  A
    path therefore survives the Zotero ``path:path:application/pdf`` form as
    one basename per path, and Windows drive letters still resolve because
    the basename is taken after normalising ``\\`` to ``/``.

    :param value: Parsed ``file`` field
    :returns: Basenames, in the order they appear, de-duplicated
    """
    basenames: list[str] = []
    for segment in value.split(";"):
        for chunk in segment.split(":"):
            candidate = chunk.strip()
            if not candidate or not _DOC_EXT_RE.search(candidate):
                continue
            name = candidate.replace("\\", "/").rstrip("/").split("/")[-1].strip()
            if name and name not in basenames:
                basenames.append(name)
    return basenames


def _build_record(entry_type: str, body: str) -> tuple[BibtexRecord | None, list[str]]:
    """Build one record from an entry body, collecting problems.

    :param entry_type: Lowercased entry type
    :param body: Text between the entry's delimiters
    :returns: ``(record, problems)``; *record* is ``None`` when unusable
    """
    problems: list[str] = []
    parts = _split_top_level(body, ",")
    if not parts:
        return None, [f"@{entry_type}: empty entry"]
    citation_key = parts[0].strip()
    if not citation_key:
        return None, [f"@{entry_type}: entry has no citation key"]
    fields: dict[str, str] = {}
    for part in parts[1:]:
        if not part.strip():
            continue
        parsed = _parse_field(part)
        if parsed is None:
            problems.append(f"{citation_key}: unparsable field {part.strip()!r}")
            continue
        name, value = parsed
        fields[name] = value
    if not fields:
        problems.append(f"{citation_key}: entry has no fields")
        return None, problems
    doi = normalize_doi(fields.get("doi", "")).lower() or None
    record = BibtexRecord(
        citation_key=citation_key,
        entry_type=entry_type,
        doi=doi,
        title=fields.get("title") or None,
        first_author=_first_author(fields.get("author", "")),
        year=_year(fields),
        file_basenames=_file_basenames(fields.get("file", "")),
        fields=fields,
    )
    logger.debug(f"parsed {citation_key = }, {entry_type = }, {record.doi = }")
    return record, problems


def parse_bibtex_text(text: str) -> BibtexParseResult:
    """Parse BibTeX *text* into normalised records.

    Never raises for malformed input: unterminated entries, entries without
    a citation key or fields, and unparsable fields are collected in
    :attr:`BibtexParseResult.problems` and the remaining entries are still
    returned.  ``@comment``, ``@preamble`` and ``@string`` blocks are
    skipped silently.

    :param text: Contents of a ``.bib`` file
    :returns: Parsed records alongside any collected problems
    """
    result = BibtexParseResult()
    if not isinstance(text, str):
        result.problems.append(f"expected str, got {type(text).__name__}")
        return result
    position = 0
    while position < len(text):
        at = text.find("@", position)
        if at == -1:
            break
        head = _ENTRY_HEAD_RE.match(text, at)
        if head is None:
            position = at + 1
            continue
        entry_type = head.group(1).strip().lower()
        opener = head.group(2)
        closer = "}" if opener == "{" else ")"
        end, next_position = _find_body_end(text, head.end(), opener, closer)
        if end is None:
            result.problems.append(
                f"@{entry_type}: entry starting at offset {at} is not terminated"
            )
            break
        body = text[head.end() : end]
        position = next_position
        if entry_type in _SKIP_ENTRY_TYPES:
            logger.debug(f"skipping @{entry_type} block")
            continue
        record, problems = _build_record(entry_type, body)
        result.problems.extend(problems)
        if record is not None:
            result.records.append(record)
    logger.debug(
        f"{len(result.records) = }, {len(result.problems) = } after parsing bibtex"
    )
    return result


def parse_bibtex_file(path: str | Path) -> BibtexParseResult:
    """Parse the BibTeX file at *path*.

    A missing or unreadable file raises (:class:`FileNotFoundError` /
    :class:`OSError`) so the CLI can report it; undecodable bytes are
    replaced rather than failing, and per-entry problems stay in the result.

    :param path: Path to a ``.bib`` file
    :returns: Parsed records alongside any collected problems
    :raises FileNotFoundError: If *path* is not a file
    """
    bib_path = Path(path)
    if not bib_path.is_file():
        raise FileNotFoundError(f"BibTeX file not found: {bib_path}")
    text = bib_path.read_text(encoding="utf-8", errors="replace")
    result = parse_bibtex_text(text)
    logger.info(
        f"Parsed {len(result.records)} BibTeX records from {bib_path.name} "
        f"({len(result.problems)} problems)"
    )
    return result
