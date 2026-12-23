#!/usr/bin/env python3
"""
Tests for reading the text in PDF images and scanned PDF pages.

PDFs are written by hand, so no PDF library is needed to make them.  Most
tests stub the OCR engine, which names an image by its colour; two run it
for real and skip when the ``ocr`` extra is not installed.

File: tests/test_read_file_pdf_ocr.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import io
import logging
import zlib
from collections import OrderedDict

import pytest
from klea_utils.mcp.errors import DocumentConversionError, OcrUnavailableError
from klea_utils.mcp.tool_impls import pdf_ocr
from klea_utils.mcp.tool_impls import read_file as read_file_module
from klea_utils.mcp.tool_impls.read_file import read_file

anydoc = pytest.importorskip("anydoc")
pytest.importorskip("PIL")
pytest.importorskip("pypdfium2")

logger = logging.getLogger(__name__)

#: Ten lines are enough for anydoc to treat a page as text; with fewer it
#: may refuse a page that also has an image.
BODY = [f"Line {number} of the body text on this page." for number in range(12)]

#: Fake OCR results, by the image colour.
LABELS = {
    (255, 0, 0): "RED FIGURE",
    (0, 128, 0): "GREEN FIGURE",
    (0, 0, 255): "SCANNED PAGE",
    (255, 255, 0): "XY",
}


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    """Give each test a fresh, empty conversion cache."""
    monkeypatch.setattr(read_file_module, "_CONVERT_CACHE", OrderedDict())


def solid(colour: tuple[int, int, int], size: tuple[int, int] = (200, 100)):
    """Return a PIL image of one colour."""
    from PIL import Image

    return Image.new("RGB", size, colour)


def drawn(text: str, size: tuple[int, int] = (900, 150)):
    """Return a PIL image with *text* drawn on it."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    draw.text((40, 40), text, fill="black", font=ImageFont.load_default(size=48))
    return image


def page(text=(), images=()) -> dict:
    """Return a page: text lines, and ``(image, (x, y, width, height))``."""
    return {"text": list(text), "images": list(images)}


FULL_PAGE = (0, 0, 612, 792)
FIGURE_BOX = (100, 100, 200, 100)


def build_pdf(pages: list[dict]) -> bytes:
    """Return a PDF with Helvetica text lines and RGB images on each page."""
    objects: list[bytes] = [b"", b""]
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    font = len(objects)
    kids = []
    for spec in pages:
        names = {}
        ops = []
        for index, (image, (x, y, width, height)) in enumerate(spec["images"]):
            pixels = zlib.compress(image.convert("RGB").tobytes())
            objects.append(
                f"<< /Type /XObject /Subtype /Image /Width {image.width} "
                f"/Height {image.height} /ColorSpace /DeviceRGB "
                f"/BitsPerComponent 8 /Filter /FlateDecode /Length {len(pixels)} >>"
                "\nstream\n".encode()
                + pixels
                + b"\nendstream"
            )
            names[f"Im{index}"] = len(objects)
            ops.append(f"q {width} 0 0 {height} {x} {y} cm /Im{index} Do Q")
        for line_number, line in enumerate(spec["text"]):
            ops.append(f"BT /F1 12 Tf 72 {740 - 18 * line_number} Td ({line}) Tj ET")
        content = "\n".join(ops).encode()
        objects.append(
            f"<< /Length {len(content)} >>\nstream\n".encode()
            + content
            + b"\nendstream"
        )
        contents = len(objects)
        xobjects = " ".join(f"/{name} {ref} 0 R" for name, ref in names.items())
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources "
            f"<< /Font << /F1 {font} 0 R >> /XObject << {xobjects} >> >> "
            f"/Contents {contents} 0 R >>".encode()
        )
        kids.append(len(objects))
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    refs = " ".join(f"{kid} 0 R" for kid in kids)
    objects[1] = f"<< /Type /Pages /Kids [{refs}] /Count {len(kids)} >>".encode()

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


def read(tmp_path, pages: list[dict]) -> dict:
    """Write a PDF of *pages* and read it with ``read_file``."""
    path = tmp_path / "doc.pdf"
    path.write_bytes(build_pdf(pages))
    return read_file(str(path), line_numbers=False, project_root=str(tmp_path))


def text_of(tmp_path, pages: list[dict]) -> str:
    """Return the text ``read_file`` gives for a PDF of *pages*."""
    result = read(tmp_path, pages)
    assert result["error"] == "", result["error"]
    return result["content"]


@pytest.fixture
def fake_ocr(monkeypatch):
    """Stub OCR: an image's text is the label for the colour at its centre."""
    calls: list[str] = []

    def image_to_text(data: bytes) -> str:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as image:
            colour = image.convert("RGB").getpixel(
                (image.width // 2, image.height // 2)
            )
        label = LABELS.get(colour, "")
        calls.append(label or "blank")
        if not label:
            raise DocumentConversionError("No text found in image")
        return label

    monkeypatch.setattr(pdf_ocr, "pdf_ocr_available", lambda: True)
    monkeypatch.setattr(pdf_ocr, "image_to_text", image_to_text)
    return calls


def test_image_text_is_added_after_the_text_by_page(tmp_path, fake_ocr):
    """Image text follows anydoc's unchanged text, in page order."""
    pages = [
        page(BODY, [(solid((0, 128, 0)), FIGURE_BOX)]),
        page(BODY),
        page(BODY, [(solid((255, 0, 0)), FIGURE_BOX)]),
    ]
    expected = anydoc.to_markdown_bytes(build_pdf(pages), "pdf").rstrip()
    content = text_of(tmp_path, pages)
    assert content.startswith(expected)
    assert content[len(expected) :] == (
        "\n\n[Image text, page 1]\nGREEN FIGURE\n[End of image text]"
        "\n\n[Image text, page 3]\nRED FIGURE\n[End of image text]"
    )


def test_repeated_tiny_and_blank_images_are_skipped(tmp_path, fake_ocr):
    """A logo on every page is read once; icons and blank images add nothing."""
    logo = solid((255, 0, 0))
    pages = [
        page(
            BODY, [(logo, FIGURE_BOX), (solid((0, 128, 0), (20, 20)), (50, 50, 20, 20))]
        ),
        page(
            BODY, [(logo, FIGURE_BOX), (solid((255, 255, 255)), (300, 100, 200, 100))]
        ),
    ]
    content = text_of(tmp_path, pages)
    assert content.count("RED FIGURE") == 1
    assert "GREEN FIGURE" not in content
    assert fake_ocr == ["RED FIGURE", "blank"]


def test_short_ocr_text_is_dropped(tmp_path, fake_ocr):
    """OCR text with fewer than four letters and digits is noise."""
    content = text_of(tmp_path, [page(BODY, [(solid((255, 255, 0)), FIGURE_BOX)])])
    assert "[Image text" not in content


def test_image_covering_a_text_page_is_not_read(tmp_path, fake_ocr):
    """A scan under its own text layer would repeat the page, so it is skipped."""
    content = text_of(tmp_path, [page(BODY, [(solid((0, 0, 255)), FULL_PAGE)])])
    assert "Line 3 of the body text" in content
    assert "SCANNED PAGE" not in content
    assert fake_ocr == []


def test_scanned_pages_are_read_and_text_pages_kept(tmp_path, fake_ocr):
    """anydoc converts the text pages; the scanned pages are read with OCR."""
    scan = (solid((0, 0, 255), (612, 792)), FULL_PAGE)
    pages = [
        page(BODY, [(solid((255, 0, 0)), FIGURE_BOX)]),
        page(images=[scan]),
        page(images=[scan]),
        page(BODY),
    ]
    with pytest.raises(anydoc.NeedsOcrError) as refused:
        anydoc.to_markdown_bytes(build_pdf(pages), "pdf")
    assert refused.value.pages == [2, 3]
    content = text_of(tmp_path, pages)
    assert content.count("Line 3 of the body text") == 2
    tail = content[content.index("[Image text, page 1]") :]
    # In page order, with the original page numbers, not those of the
    # text-only part anydoc converted.
    assert tail == (
        "[Image text, page 1]\nRED FIGURE\n[End of image text]\n\n"
        "[Page 2 text, read with OCR]\nSCANNED PAGE\n[End of page 2 text]\n\n"
        "[Page 3 text, read with OCR]\nSCANNED PAGE\n[End of page 3 text]"
    )


def test_scan_anydoc_drops_silently_is_read_as_an_image(tmp_path, fake_ocr):
    """anydoc accepts one scanned page between text pages and drops it.

    The scan is an image on a page without text, so its text still comes
    back.
    """
    scan = (solid((0, 0, 255), (612, 792)), FULL_PAGE)
    pages = [page(BODY), page(images=[scan]), page(BODY)]
    expected = anydoc.to_markdown_bytes(build_pdf(pages), "pdf").rstrip()
    assert "SCANNED" not in expected
    content = text_of(tmp_path, pages)
    assert content == (
        f"{expected}\n\n[Image text, page 2]\nSCANNED PAGE\n[End of image text]"
    )


def test_fully_scanned_pdf_is_read_page_by_page(tmp_path, fake_ocr):
    """A PDF of scans only gives the OCR text of each page."""
    scan = (solid((0, 0, 255), (612, 792)), FULL_PAGE)
    content = text_of(tmp_path, [page(images=[scan]), page(images=[scan])])
    assert content == (
        "[Page 1 text, read with OCR]\nSCANNED PAGE\n[End of page 1 text]\n\n"
        "[Page 2 text, read with OCR]\nSCANNED PAGE\n[End of page 2 text]"
    )


def test_image_only_pdf_refused_as_unsupported_is_read(tmp_path, fake_ocr):
    """anydoc refuses a page with little text and an image as image based."""
    # The image covers the page centre, which the fake OCR looks at.
    pages = [page(BODY[:3], [(solid((255, 0, 0)), (206, 346, 200, 100))])]
    with pytest.raises(anydoc.UnsupportedError):
        anydoc.to_markdown_bytes(build_pdf(pages), "pdf")
    content = text_of(tmp_path, pages)
    assert content == "[Page 1 text, read with OCR]\nRED FIGURE\n[End of page 1 text]"
    assert fake_ocr == ["RED FIGURE"]


def test_blank_scan_keeps_the_original_error(tmp_path, fake_ocr):
    """When OCR finds nothing either, anydoc's error is reported as before."""
    blank = (solid((255, 255, 255), (612, 792)), FULL_PAGE)
    result = read(tmp_path, [page(images=[blank])])
    assert "NeedsOcrError" in result["error"]


def test_limit_note_counts_pages_not_read(tmp_path, fake_ocr, monkeypatch):
    """Past the limit, pages and images are counted, not rendered or read."""
    monkeypatch.setattr(pdf_ocr, "_MAX_IMAGES", 2)
    scan = (solid((0, 0, 255), (612, 792)), FULL_PAGE)
    content = text_of(tmp_path, [page(images=[scan]) for _ in range(4)])
    assert content.count("SCANNED PAGE") == 2
    assert content.rstrip().endswith("[2 more pages were not read with OCR]")
    assert len(fake_ocr) == 2


def test_limit_note_counts_images_not_read(tmp_path, fake_ocr, monkeypatch):
    monkeypatch.setattr(pdf_ocr, "_MAX_IMAGES", 1)
    pages = [
        page(BODY, [(solid((255, 0, 0)), FIGURE_BOX)]),
        page(BODY, [(solid((0, 128, 0)), FIGURE_BOX)]),
    ]
    content = text_of(tmp_path, pages)
    assert "RED FIGURE" in content
    assert "GREEN FIGURE" not in content
    assert content.rstrip().endswith("[1 more images were not read]")


def test_without_the_extra_nothing_changes(tmp_path, monkeypatch):
    """Without OCR, text PDFs read as before and scanned ones still fail."""
    monkeypatch.setattr(pdf_ocr, "pdf_ocr_available", lambda: False)
    text_pages = [page(BODY, [(solid((255, 0, 0)), FIGURE_BOX)])]
    expected = anydoc.to_markdown_bytes(build_pdf(text_pages), "pdf")
    assert text_of(tmp_path, text_pages).rstrip() == expected.rstrip()

    scan = (solid((0, 0, 255), (612, 792)), FULL_PAGE)
    assert "NeedsOcrError" in read(tmp_path, [page(images=[scan])])["error"]


def test_missing_engine_keeps_the_text(tmp_path, monkeypatch):
    """If the OCR engine cannot load, the text is returned without images."""

    def missing(_data: bytes) -> str:
        raise OcrUnavailableError("no engine")

    monkeypatch.setattr(pdf_ocr, "pdf_ocr_available", lambda: True)
    monkeypatch.setattr(pdf_ocr, "image_to_text", missing)
    pages = [page(BODY, [(solid((255, 0, 0)), FIGURE_BOX)])]
    expected = anydoc.to_markdown_bytes(build_pdf(pages), "pdf")
    assert text_of(tmp_path, pages).rstrip() == expected.rstrip()


def test_other_conversion_errors_are_not_retried(tmp_path, fake_ocr):
    """A broken PDF reports anydoc's error and is not read with OCR."""
    path = tmp_path / "broken.pdf"
    path.write_bytes(b"%PDF-1.4 junk")
    result = read_file(str(path), project_root=str(tmp_path))
    assert result["error"].startswith("Could not convert file to text")
    assert fake_ocr == []


def test_scanned_pdf_errors_without_pdf_support(monkeypatch):
    """read_scanned_pdf only handles errors about OCR."""
    monkeypatch.setattr(pdf_ocr, "pdf_ocr_available", lambda: True)
    assert pdf_ocr.read_scanned_pdf(b"%PDF", anydoc.MalformedError("bad")) is None


requires_ocr = pytest.mark.skipif(
    not pdf_ocr.pdf_ocr_available(), reason="needs the ocr extra"
)


@requires_ocr
def test_real_ocr_reads_a_figure_in_a_text_pdf(tmp_path):
    content = text_of(
        tmp_path, [page(BODY, [(drawn("FIGURE LABEL 42"), (72, 100, 450, 75))])]
    )
    tail = content[content.index("[Image text, page 1]") :]
    assert "FIGURE LABEL 42" in tail


@requires_ocr
def test_real_ocr_reads_a_scanned_page(tmp_path):
    scan = drawn("SCANNED HELLO WORLD", (1224, 1584))
    content = text_of(tmp_path, [page(images=[(scan, FULL_PAGE)])])
    assert content.startswith("[Page 1 text, read with OCR]\n")
    assert "SCANNED HELLO WORLD" in content
