#!/usr/bin/env python3
"""
Read the text in PDF images and scanned PDF pages with OCR.

anydoc reads the text of a PDF but drops its images, and refuses a PDF with
scanned pages (``NeedsOcrError``, or ``UnsupportedError`` for a PDF that is
only images).  With the ``ocr`` extra, the images on text pages and the
scanned pages are read with OCR and their text is added after anydoc's
Markdown, grouped by page.  anydoc's PDF Markdown has no page markers, so
the text cannot be placed next to its figure; each block names its page
instead.

File: klea_utils/mcp/tool_impls/pdf_ocr.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import hashlib
import importlib.util
import io
import logging
import threading
from typing import Any

from klea_utils.mcp.errors import DocumentConversionError, OcrUnavailableError
from klea_utils.mcp.tool_impls.doc_images import (
    _MAX_IMAGES,
    _MIN_SIDE,
    _MIN_TEXT_CHARS,
)
from klea_utils.mcp.tool_impls.ocr import image_to_text, ocr_available

logger = logging.getLogger(__name__)

#: Scale for rendering a scanned page (2 = 144 dpi).  On real scans higher
#: scales read the same text in about the same time.
_PAGE_SCALE = 2.0

#: Longest side (px) of a rendered page, so a poster-sized page cannot take
#: hundreds of megabytes.
_MAX_PAGE_SIDE = 4000

#: Images with more pixels than this are not read, for the same reason.
_MAX_IMAGE_PIXELS = 40_000_000

#: An image covering this share of a page that has text is a scan under its
#: own text layer (or a background); reading it would repeat the page.
_PAGE_COVER = 0.9

#: Pages with fewer letters and digits than this count as having no text.
_MIN_PAGE_TEXT = 20

#: pypdfium2 is not safe to use from several threads at once.
_PDFIUM_LOCK = threading.Lock()


def pdf_ocr_available() -> bool:
    """Return whether PDF images and pages can be read with OCR.

    :returns: ``True`` when the ``ocr`` extra (rapidocr and pypdfium2) is
        installed.
    """
    return ocr_available() and importlib.util.find_spec("pypdfium2") is not None


def add_pdf_image_text(markdown: str, data: bytes) -> str:
    """Return *markdown* with the text of the PDF's images added at the end.

    Without the OCR extra, or when the PDF has no readable images, *markdown*
    is returned unchanged.

    :param markdown: anydoc's Markdown for the PDF.
    :param data: Raw PDF content.
    :returns: The Markdown with the image text added.
    """
    if not pdf_ocr_available():
        return markdown
    blocks = _read_pdf(data, scanned=frozenset())
    if not blocks:
        return markdown
    return _join(markdown, blocks)


def read_scanned_pdf(data: bytes, error: Exception) -> str | None:
    """Return the text of a PDF that anydoc refused because it needs OCR.

    The pages anydoc can read are converted by it, and the scanned pages are
    read with OCR.  Returns ``None`` when *error* is not about OCR, when the
    OCR extra is missing, or when OCR finds no text either, so the caller
    reports *error*.

    :param data: Raw PDF content.
    :param error: The ``ConvertError`` anydoc raised for the whole PDF.
    :returns: Markdown for the PDF, or ``None``.
    """
    # Lazy: anydoc is optional ([mcp] extra) and read_file already imports
    # it lazily for the same reason.
    import anydoc

    if isinstance(error, anydoc.NeedsOcrError):
        pages: set[int] | None = set(error.pages)
    elif isinstance(error, anydoc.UnsupportedError):
        # A PDF of images only ("no extractable text") is refused outright.
        pages = None
    else:
        return None
    if not pdf_ocr_available():
        logger.info("Not reading the scanned PDF: the OCR extra is missing")
        return None

    page_count = _page_count(data)
    if page_count is None:
        return None
    if pages is None:
        pages = set(range(1, page_count + 1))
    scanned = frozenset(page for page in pages if 1 <= page <= page_count)
    logger.info(f"Reading {len(scanned)} of {page_count} PDF pages with OCR")

    markdown = ""
    if len(scanned) < page_count:
        keep = [page for page in range(1, page_count + 1) if page not in scanned]
        converted = _convert_pages(data, keep)
        if converted is None:
            scanned = frozenset(range(1, page_count + 1))
        else:
            markdown = converted

    blocks = _read_pdf(data, scanned=scanned)
    if blocks is None:
        return None
    if not markdown.strip() and not any(page for page, _ in blocks):
        logger.warning("OCR found no text in the scanned PDF")
        return None
    return _join(markdown, blocks)


def _read_pdf(data: bytes, scanned: frozenset[int]) -> list[tuple[int, str]] | None:
    """Read the *scanned* pages whole, and the images on the other pages.

    :param data: Raw PDF content.
    :param scanned: 1-based numbers of the pages to read whole.
    :returns: ``(page, text)`` blocks in page order, with ``page`` 0 for a
        note about what was not read, or ``None`` when the PDF cannot be
        opened or OCR is unavailable.
    """
    # Lazy: pypdfium2 comes with the optional [ocr] extra.
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            logger.warning(f"Could not open the PDF to read it with OCR: {exc}")
            return None
    try:
        return _read_targets(pdf, scanned)
    except OcrUnavailableError as exc:
        logger.warning(f"Not reading the PDF with OCR: {exc}")
        return None
    finally:
        with _PDFIUM_LOCK:
            pdf.close()


def _read_targets(pdf: Any, scanned: frozenset[int]) -> list[tuple[int, str]]:
    """Read the pages and images :func:`_targets` picks, within the limit.

    At most :data:`_MAX_IMAGES` pages and images are read, scanned pages
    first as they hold the main text.  Only those are rendered.

    :param pdf: An open ``PdfDocument``.
    :param scanned: 1-based numbers of the pages to read whole.
    :returns: ``(page, text)`` blocks, as for :func:`_read_pdf`.
    :raises OcrUnavailableError: when the OCR engine cannot be loaded.
    """
    with _PDFIUM_LOCK:
        targets = _targets(pdf, scanned)
    logger.debug(f"{len(targets) = }")

    blocks: list[tuple[int, str]] = []
    for page, image in targets[:_MAX_IMAGES]:
        with _PDFIUM_LOCK:
            png = (
                _render_page(pdf, page) if image is None else _render_image(image, page)
            )
        if png is None:
            continue
        text = _ocr(png, page)
        if text is None:
            continue
        if image is None:
            block = (
                f"[Page {page} text, read with OCR]\n{text}\n[End of page {page} text]"
            )
        else:
            block = f"[Image text, page {page}]\n{text}\n[End of image text]"
        blocks.append((page, block))
    logger.info(f"Read text from {len(blocks)} PDF pages and images with OCR")

    blocks.sort(key=lambda block: block[0])
    rest = targets[_MAX_IMAGES:]
    pages_left = sum(image is None for _page, image in rest)
    images_left = len(rest) - pages_left
    if rest:
        logger.warning(
            f"{pages_left} pages and {images_left} images were not read: "
            f"limit is {_MAX_IMAGES}"
        )
    if pages_left:
        blocks.append((0, f"[{pages_left} more pages were not read with OCR]"))
    if images_left:
        blocks.append((0, f"[{images_left} more images were not read]"))
    return blocks


def _targets(pdf: Any, scanned: frozenset[int]) -> list[tuple[int, Any]]:
    """List what to read: the scanned pages, then the images on other pages.

    Uses only the PDF's structure, so nothing is rendered yet.  Images on
    scanned pages are skipped, since the page is read whole, and so are
    repeated and tiny images, and an image covering a page that has text.

    :param pdf: An open ``PdfDocument``.
    :param scanned: 1-based numbers of the pages to read whole.
    :returns: ``(page, image)`` pairs, with ``image`` ``None`` for a page
        read whole.
    """
    targets: list[tuple[int, Any]] = [(page, None) for page in sorted(scanned)]
    seen: set[str] = set()
    for page in range(1, len(pdf) + 1):
        if page in scanned:
            continue
        for image in _page_images(pdf, page):
            digest = hashlib.sha256(bytes(image.get_data())).hexdigest()
            if digest in seen:
                # A repeated image (a logo on every page) is read once.
                continue
            seen.add(digest)
            targets.append((page, image))
    return targets


def _page_images(pdf: Any, page: int) -> list[Any]:
    """Return the image objects on a page that may hold text.

    :param pdf: An open ``PdfDocument``.
    :param page: 1-based page number.
    :returns: ``PdfImage`` objects.
    """
    import pypdfium2 as pdfium
    import pypdfium2.raw as pdfium_c

    try:
        pdf_page = pdf[page - 1]
        images = list(pdf_page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]))
        if not images:
            return []
        width, height = pdf_page.get_size()
        text = pdf_page.get_textpage().get_text_range()
    except pdfium.PdfiumError as exc:
        logger.warning(f"Could not list the images on page {page}: {exc}")
        return []
    has_text = sum(char.isalnum() for char in text) >= _MIN_PAGE_TEXT
    page_area = max(width * height, 1.0)

    kept = []
    for image in images:
        try:
            left, bottom, right, top = image.get_bounds()
            px_width, px_height = image.get_px_size()
        except pdfium.PdfiumError as exc:
            logger.debug(f"Could not size an image on page {page}: {exc}")
            continue
        cover = _visible_area((left, bottom, right, top), (width, height)) / page_area
        if has_text and cover >= _PAGE_COVER:
            logger.debug(f"Skipping an image covering page {page}")
            continue
        if min(px_width, px_height) < _MIN_SIDE:
            continue
        if px_width * px_height > _MAX_IMAGE_PIXELS:
            logger.info(f"Skipping a {px_width}x{px_height} image on page {page}")
            continue
        kept.append(image)
    return kept


def _visible_area(
    box: tuple[float, float, float, float], page: tuple[float, float]
) -> float:
    """Return the area of *box* (left, bottom, right, top) on the page."""
    left, bottom, right, top = box
    width, height = page
    visible_width = min(right, width) - max(left, 0.0)
    visible_height = min(top, height) - max(bottom, 0.0)
    return max(0.0, visible_width) * max(0.0, visible_height)


def _render_page(pdf: Any, page: int) -> bytes | None:
    """Render a whole page for OCR.

    :param pdf: An open ``PdfDocument``.
    :param page: 1-based page number.
    :returns: The page as PNG, or ``None`` when it cannot be rendered.
    """
    import pypdfium2 as pdfium

    try:
        pdf_page = pdf[page - 1]
        width, height = pdf_page.get_size()
        scale = min(_PAGE_SCALE, _MAX_PAGE_SIDE / max(width, height, 1.0))
        image = pdf_page.render(scale=scale).to_pil()
    except pdfium.PdfiumError as exc:
        logger.warning(f"Could not render page {page}: {exc}")
        return None
    return _to_png(image)


def _render_image(image: Any, page: int) -> bytes | None:
    """Render an image object at its own resolution for OCR.

    :param image: A ``PdfImage``.
    :param page: 1-based page number, for logging.
    :returns: The image as PNG, or ``None`` when it cannot be rendered.
    """
    import pypdfium2 as pdfium

    try:
        # render=True applies the image's mask and rotation, as it is shown.
        rendered = image.get_bitmap(render=True).to_pil()
    except pdfium.PdfiumError as exc:
        logger.debug(f"Could not render an image on page {page}: {exc}")
        return None
    return _to_png(rendered)


def _to_png(image: Any) -> bytes:
    """Return *image* as PNG, with any transparency over white like the page.

    :param image: A PIL image.
    :returns: PNG bytes.
    """
    # Lazy: Pillow comes with the optional [ocr] extra (rapidocr needs it).
    from PIL import Image

    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        background = Image.new("RGBA", image.size, (255, 255, 255, 255))
        image = Image.alpha_composite(background, image)
    buffer = io.BytesIO()
    image.convert("RGB").save(buffer, format="PNG")
    return buffer.getvalue()


def _ocr(png: bytes, page: int) -> str | None:
    """Read *png* with OCR, dropping results too short to be real text.

    :param png: The image or page as PNG.
    :param page: 1-based page number, for logging.
    :returns: The text, or ``None`` when there is none.
    :raises OcrUnavailableError: when the OCR engine cannot be loaded.
    """
    try:
        text = image_to_text(png)
    except DocumentConversionError as exc:
        logger.debug(f"No text from page {page}: {exc}")
        return None
    if sum(char.isalnum() for char in text) < _MIN_TEXT_CHARS:
        logger.debug(f"Dropping short OCR text from page {page}: {text!r}")
        return None
    return text


def _page_count(data: bytes) -> int | None:
    """Return the number of pages in the PDF, or ``None`` if it cannot be opened."""
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(data)
        except pdfium.PdfiumError as exc:
            logger.warning(f"Could not open the PDF to read it with OCR: {exc}")
            return None
        try:
            return len(pdf)
        finally:
            pdf.close()


def _convert_pages(data: bytes, pages: list[int]) -> str | None:
    """Convert only *pages* of the PDF with anydoc.

    :param data: Raw PDF content.
    :param pages: 1-based numbers of the pages to keep.
    :returns: Their Markdown, or ``None`` when anydoc refuses them too.
    """
    import anydoc
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK:
        try:
            pdf = pdfium.PdfDocument(data)
            try:
                part = pdfium.PdfDocument.new()
                try:
                    part.import_pages(pdf, [page - 1 for page in pages])
                    buffer = io.BytesIO()
                    part.save(buffer)
                finally:
                    part.close()
            finally:
                pdf.close()
        except pdfium.PdfiumError as exc:
            logger.warning(f"Could not split the PDF: {exc}")
            return None
    try:
        return anydoc.to_markdown_bytes(buffer.getvalue(), "pdf")
    except anydoc.ConvertError as exc:
        logger.info(f"anydoc could not convert the text pages either: {exc}")
        return None


def _join(markdown: str, blocks: list[tuple[int, str]]) -> str:
    """Add the OCR *blocks* after *markdown*."""
    texts = [text for _page, text in blocks]
    if not texts:
        return markdown
    if not markdown.strip():
        return "\n\n".join(texts) + "\n"
    return f"{markdown.rstrip()}\n\n" + "\n\n".join(texts) + "\n"
