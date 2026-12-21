#!/usr/bin/env python3
"""
Tests for reading the text in images embedded in documents.

Documents are small ODT files written with zipfile, so no office library is
needed.  Most tests stub the OCR engine; one runs it for real and skips when
the ``ocr`` extra is not installed.

File: tests/test_read_file_doc_images.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import io
import logging
import zipfile
from collections import OrderedDict
from pathlib import Path

import pytest
from klea_utils.mcp.errors import DocumentConversionError, OcrUnavailableError
from klea_utils.mcp.tool_impls import doc_images
from klea_utils.mcp.tool_impls import read_file as read_file_module
from klea_utils.mcp.tool_impls.doc_images import _insert_after_anchors, add_image_text
from klea_utils.mcp.tool_impls.read_file import read_file

pytest.importorskip("anydoc")
pytest.importorskip("PIL")

logger = logging.getLogger(__name__)

ODT_NS = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'xmlns:xlink="http://www.w3.org/1999/xlink" '
    'xmlns:svg="urn:oasis:names:tc:opendocument:xmlns:svg-compatible:1.0"'
)


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    """Give each test a fresh, empty conversion cache."""
    monkeypatch.setattr(read_file_module, "_CONVERT_CACHE", OrderedDict())


def png(text: str = "", size: tuple[int, int] = (900, 150)) -> bytes:
    """Return a PNG with *text* drawn on it (blank when empty)."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", size, "white")
    if text:
        draw = ImageDraw.Draw(image)
        draw.text((40, 40), text, fill="black", font=ImageFont.load_default(size=36))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def para(text: str) -> str:
    """Return an ODT paragraph."""
    return f"<text:p>{text}</text:p>"


def picture(name: str) -> str:
    """Return an ODT paragraph holding the picture *name*."""
    return (
        '<text:p><draw:frame svg:width="5in" svg:height="1in">'
        f'<draw:image xlink:href="Pictures/{name}"/></draw:frame></text:p>'
    )


def write_odt(path: Path, body: list[str], pictures: dict[str, bytes]) -> Path:
    """Write an ODT with the given body XML and pictures."""
    entries = "".join(
        f'<manifest:file-entry manifest:full-path="Pictures/{name}" '
        'manifest:media-type="image/png"/>'
        for name in pictures
    )
    with zipfile.ZipFile(path, "w") as odt:
        odt.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        odt.writestr(
            "META-INF/manifest.xml",
            '<?xml version="1.0"?><manifest:manifest xmlns:manifest='
            '"urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" '
            'manifest:version="1.2"><manifest:file-entry manifest:full-path="/" '
            'manifest:media-type="application/vnd.oasis.opendocument.text"/>'
            '<manifest:file-entry manifest:full-path="content.xml" '
            f'manifest:media-type="text/xml"/>{entries}</manifest:manifest>',
        )
        odt.writestr(
            "content.xml",
            f'<?xml version="1.0"?><office:document-content {ODT_NS} '
            'office:version="1.2"><office:body><office:text>'
            f"{''.join(body)}</office:text></office:body></office:document-content>",
        )
        for name, data in pictures.items():
            odt.writestr(f"Pictures/{name}", data)
    return path


@pytest.fixture
def fake_ocr(monkeypatch):
    """Stub OCR: an image's text is the label stored in its PNG metadata."""
    calls: list[bytes] = []

    def image_to_text(data: bytes) -> str:
        from PIL import Image

        calls.append(data)
        with Image.open(io.BytesIO(data)) as image:
            label = image.info.get("label", "")
        if not label:
            raise DocumentConversionError("No text found in image")
        return label

    monkeypatch.setattr(doc_images, "ocr_available", lambda: True)
    monkeypatch.setattr(doc_images, "image_to_text", image_to_text)
    return calls


def labelled_png(label: str, size: tuple[int, int] = (400, 100)) -> bytes:
    """Return a PNG whose stub OCR text is *label*."""
    from PIL import Image
    from PIL.PngImagePlugin import PngInfo

    info = PngInfo()
    if label:
        info.add_text("label", label)
    buffer = io.BytesIO()
    Image.new("RGB", size, "white").save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


def read(path: Path) -> dict:
    """Read *path* with read_file, without line numbers."""
    result = read_file(str(path), project_root=str(path.parent), line_numbers=False)
    logger.debug(f"{result = }")
    return result


def test_image_text_is_read_in_place(tmp_path):
    pytest.importorskip("rapidocr")
    path = write_odt(
        tmp_path / "doc.odt",
        [para("Before the figure."), picture("a.png"), para("After the figure.")],
        {"a.png": png("Spike rate 12 Hz at 4 nA")},
    )
    result = read(path)
    assert result["error"] == ""
    content = result["content"]
    squashed = "".join(content.split()).lower()
    assert "spikerate12hzat4na" in squashed
    assert (
        content.index("Before the figure.")
        < content.index("[Image text]")
        < content.index("After the figure.")
    )


def test_images_are_placed_after_the_block_they_follow(tmp_path, fake_ocr):
    path = write_odt(
        tmp_path / "doc.odt",
        [
            picture("first.png"),
            para("Intro text."),
            picture("one.png"),
            picture("two.png"),
            para("Closing text."),
        ],
        {
            "first.png": labelled_png("FIRST"),
            "one.png": labelled_png("FIGURE ONE"),
            "two.png": labelled_png("FIGURE TWO"),
        },
    )
    content = read(path)["content"]
    order = [
        content.index(text)
        for text in ("FIRST", "Intro", "FIGURE ONE", "FIGURE TWO", "Closing")
    ]
    assert order == sorted(order)
    assert content.count("[Image text]") == 3
    assert content.count("[End of image text]") == 3


def test_repeated_tiny_and_blank_images_are_skipped(tmp_path, fake_ocr):
    path = write_odt(
        tmp_path / "doc.odt",
        [
            picture("logo.png"),
            para("Body text."),
            picture("icon.png"),
            picture("blank.png"),
            picture("logo2.png"),
        ],
        {
            "logo.png": labelled_png("LOGO"),
            "icon.png": labelled_png("ICON", size=(16, 16)),
            "blank.png": labelled_png(""),
            "logo2.png": labelled_png("LOGO"),
        },
    )
    content = read(path)["content"]
    assert content.count("LOGO") == 1
    assert "ICON" not in content
    assert content.count("[Image text]") == 1
    # The repeated logo is not read twice and the icon is not read at all.
    assert len(fake_ocr) == 2


def test_without_the_ocr_extra_the_markdown_is_unchanged(tmp_path, monkeypatch):
    def fail(data: bytes) -> str:
        raise AssertionError("OCR must not run without the extra")

    monkeypatch.setattr(doc_images, "ocr_available", lambda: False)
    monkeypatch.setattr(doc_images, "image_to_text", fail)
    path = write_odt(
        tmp_path / "doc.odt",
        [para("Only text."), picture("a.png")],
        {"a.png": labelled_png("A")},
    )
    result = read(path)
    assert result["error"] == ""
    assert result["content"] == "Only text."


def test_missing_inference_engine_keeps_the_markdown(tmp_path, monkeypatch):
    def unavailable(data: bytes) -> str:
        raise OcrUnavailableError("install klea_utils[ocr]")

    monkeypatch.setattr(doc_images, "ocr_available", lambda: True)
    monkeypatch.setattr(doc_images, "image_to_text", unavailable)
    path = write_odt(
        tmp_path / "doc.odt",
        [para("Only text."), picture("a.png")],
        {"a.png": labelled_png("A")},
    )
    result = read(path)
    assert result["error"] == ""
    assert result["content"] == "Only text."


def test_short_ocr_text_is_dropped(tmp_path, fake_ocr):
    path = write_odt(
        tmp_path / "doc.odt",
        [para("Text."), picture("logo.png"), picture("label.png")],
        {"logo.png": labelled_png("II"), "label.png": labelled_png("START")},
    )
    content = read(path)["content"]
    assert "II" not in content
    assert "START" in content
    assert content.count("[Image text]") == 1


def test_images_over_the_limit_are_noted(tmp_path, fake_ocr, monkeypatch):
    monkeypatch.setattr(doc_images, "_MAX_IMAGES", 1)
    path = write_odt(
        tmp_path / "doc.odt",
        [para("Text."), picture("a.png"), picture("b.png")],
        {"a.png": labelled_png("ALPHA"), "b.png": labelled_png("BRAVO")},
    )
    content = read(path)["content"]
    assert "ALPHA" in content
    assert "BRAVO" not in content
    assert content.rstrip().endswith("[1 more images were not read]")


def test_pdf_is_not_parsed(monkeypatch):
    monkeypatch.setattr(doc_images, "ocr_available", lambda: True)
    assert add_image_text("# Title\n", b"not a pdf", "pdf") == "# Title\n"


def test_anchor_is_found_through_markdown_escapes():
    markdown = "# Results\\_one \\*two*\n\nSee \\[ref].\n\nNext.\n"
    result = _insert_after_anchors(markdown, [("See [ref].", "IMG")])
    assert result == "# Results\\_one \\*two*\n\nSee \\[ref].\n\nIMG\n\nNext.\n"


def test_anchor_at_the_end_and_unknown_anchor():
    markdown = "First.\n\nLast.\n"
    result = _insert_after_anchors(
        markdown, [("Last.", "END"), ("Not in the document", "LOST")]
    )
    assert result == "First.\n\nLast.\n\nEND\n\nLOST\n"
