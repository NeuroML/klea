#!/usr/bin/env python3
"""
Read the text in images embedded in documents (DOCX, EPUB, ODT, ...).

anydoc's Markdown drops embedded images, so text inside figures is lost.  Its
document model keeps them as assets, with their place among the blocks, so
each image is read with OCR and its text is put back into the Markdown after
the block it follows.  PDF has no document model in anydoc and is handled in
``pdf_ocr`` instead.

File: klea_utils/mcp/tool_impls/doc_images.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import hashlib
import io
import logging
from collections.abc import Iterable, Iterator
from typing import TYPE_CHECKING, Any

from klea_utils.mcp.errors import DocumentConversionError, OcrUnavailableError
from klea_utils.mcp.tool_impls.ocr import image_to_text, ocr_available

if TYPE_CHECKING:
    from anydoc import Format

logger = logging.getLogger(__name__)

#: Media types rapidocr can read.  Vector formats (EMF, WMF, SVG) are skipped.
_RASTER_TYPES = frozenset(
    {"image/png", "image/jpeg", "image/tiff", "image/bmp", "image/webp"}
)

#: Images with a side shorter than this (px) are icons, bullets or rules.
_MIN_SIDE = 32

#: Most images read per document, so a document full of images cannot stall
#: the read.
_MAX_IMAGES = 50

#: Tails of the preceding block's text tried, longest first, to find where
#: the image text goes.  A shorter tail still matches when the block has a
#: link or markup the Markdown spells differently.
_ANCHOR_TAILS = (80, 30, 12)

#: OCR results with fewer letters and digits than this are dropped: on real
#: documents they come from logos and decorations (e.g. "II", "AO.").
_MIN_TEXT_CHARS = 4

#: Formats without a document model or without embedded images.
_SKIP_FORMATS = frozenset({"pdf", "csv"})


def add_image_text(markdown: str, data: bytes, fmt: "Format | None") -> str:
    """Return *markdown* with the text of the document's images added.

    Each image's text goes after the block it follows, between
    ``[Image text]`` and ``[End of image text]`` lines.  Without the OCR
    extra, or when the document has no readable images, *markdown* is
    returned unchanged.

    :param markdown: anydoc's Markdown for the document.
    :param data: Raw document content.
    :param fmt: anydoc format name, or ``None`` when detected from content.
    :returns: The Markdown with the image text added.
    """
    if fmt in _SKIP_FORMATS or not ocr_available():
        return markdown

    # Lazy: anydoc is optional ([mcp] extra) and read_file already imports
    # it lazily for the same reason.
    import anydoc

    try:
        document = anydoc.to_document(data, fmt)
    except anydoc.ConvertError as exc:
        logger.warning(f"Could not read the images in the document: {exc!r}")
        return markdown
    if not document.assets:
        return markdown

    assets = {asset.id: asset for asset in document.assets}
    placements = list(_image_placements(document.blocks))
    logger.debug(f"{len(assets) = }\n{len(placements) = }")

    inserts: list[tuple[str, str]] = []
    seen: set[str] = set()
    read = skipped = 0
    for anchor, asset_id in placements:
        asset = assets.get(asset_id)
        if asset is None or not _worth_reading(asset):
            continue
        digest = hashlib.sha256(asset.data).hexdigest()
        if digest in seen:
            # A repeated image (a logo) is read and shown once.
            continue
        seen.add(digest)
        if read >= _MAX_IMAGES:
            skipped += 1
            continue
        read += 1
        try:
            text = image_to_text(asset.data)
        except OcrUnavailableError as exc:
            logger.warning(f"Not reading the images in the document: {exc}")
            return markdown
        except DocumentConversionError as exc:
            logger.debug(f"No text from image {asset_id}: {exc}")
            continue
        if sum(char.isalnum() for char in text) < _MIN_TEXT_CHARS:
            logger.debug(f"Dropping short OCR text from image {asset_id}: {text!r}")
            continue
        inserts.append((anchor, f"[Image text]\n{text}\n[End of image text]"))

    logger.info(
        f"Read text from {len(inserts)} images "
        f"({len(seen)} distinct images, {len(placements)} placements)"
    )
    result = _insert_after_anchors(markdown, inserts)
    if skipped:
        logger.warning(f"{skipped} images were not read: limit is {_MAX_IMAGES}")
        result = f"{result.rstrip()}\n\n[{skipped} more images were not read]\n"
    return result


def _worth_reading(asset: Any) -> bool:
    """Return whether *asset* is a raster image big enough to hold text.

    :param asset: An anydoc ``Asset``.
    :returns: ``True`` when the image should be read with OCR.
    """
    if asset.media_type not in _RASTER_TYPES:
        return False
    # Lazy: Pillow comes with the optional [ocr] extra (rapidocr needs it).
    from PIL import Image

    try:
        with Image.open(io.BytesIO(asset.data)) as image:
            width, height = image.size
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        logger.debug(f"Cannot open image {asset.id}: {exc!r}")
        return False
    return min(width, height) >= _MIN_SIDE


def _image_placements(blocks: Iterable[Any]) -> Iterator[tuple[str, int]]:
    """Yield ``(anchor, asset_id)`` for each image, in document order.

    The anchor is the text of the top-level block the image text should
    follow: the image's own block when it has text (an image inside a
    paragraph, list or table), else the last block before it with text.

    :param blocks: The document's top-level blocks.
    :returns: An iterator of anchor text and asset id pairs.
    """
    anchor = ""
    for block in blocks:
        text = _block_text(block)
        if text.strip():
            anchor = text
        for asset_id in _block_assets(block):
            yield anchor, asset_id


def _block_text(block: Any) -> str:
    """Return the plain text of *block* and everything nested in it."""
    parts: list[str] = []
    if block.text:
        parts.append(block.text)
    parts.extend(_inline_text(block.content or []))
    for child in _child_blocks(block):
        parts.append(_block_text(child))
    return " ".join(part for part in parts if part)


def _inline_text(inlines: Iterable[Any]) -> Iterator[str]:
    """Yield the text of *inlines*, following links and other containers."""
    for inline in inlines:
        if inline.text:
            yield inline.text
        if inline.content:
            yield from _inline_text(inline.content)


def _block_assets(block: Any) -> Iterator[int]:
    """Yield the asset ids of the images in *block*, in order."""
    yield from _inline_assets(block.content or [])
    for child in _child_blocks(block):
        yield from _block_assets(child)


def _inline_assets(inlines: Iterable[Any]) -> Iterator[int]:
    """Yield the asset ids of the images in *inlines*, in order."""
    for inline in inlines:
        source = inline.source
        if inline.kind == "image" and source is not None and source.kind == "asset":
            yield source.asset_id
        if inline.content:
            yield from _inline_assets(inline.content)


def _child_blocks(block: Any) -> Iterator[Any]:
    """Yield the blocks nested in *block*: quotes, list items, table cells."""
    yield from block.blocks or []
    if block.list is not None:
        for item in block.list.items:
            yield from item.blocks
    if block.table is not None:
        for row in block.table.grid:
            for slot in row:
                if slot.cell is not None:
                    yield from slot.cell.blocks


def _insert_after_anchors(markdown: str, inserts: list[tuple[str, str]]) -> str:
    """Insert each text after the Markdown block holding its anchor.

    Anchors are matched on letters and digits only (case kept, so the
    character positions stay aligned), so Markdown escapes and markup do not
    get in the way, and each search starts where the last one
    matched, so repeated text is matched in order.  A text whose anchor is
    not found is added at the end.

    :param markdown: The document's Markdown.
    :param inserts: ``(anchor, text)`` pairs in document order.
    :returns: The Markdown with the texts inserted.
    """
    positions = [index for index, char in enumerate(markdown) if char.isalnum()]
    squashed = "".join(markdown[index] for index in positions)

    placed: list[tuple[int, str]] = []
    unplaced: list[str] = []
    cursor = 0
    position = 0
    last_key = ""
    for anchor, text in inserts:
        key = "".join(char for char in anchor if char.isalnum())
        if key and key != last_key:
            # Images after the same block share its position.
            found = _find_tail(squashed, key, cursor)
            if found is None:
                logger.debug(f"Anchor not found in the Markdown: {anchor[-40:]!r}")
                unplaced.append(text)
                continue
            last_key = key
            start, length = found
            cursor = start + length
            end = positions[cursor - 1]
            block_end = markdown.find("\n\n", end)
            if block_end == -1:
                block_end = len(markdown.rstrip("\n"))
            position = block_end
        placed.append((position, text))

    pieces: list[str] = []
    last = 0
    for position, text in placed:
        pieces.append(markdown[last:position])
        pieces.append(f"\n\n{text}" if position else f"{text}\n\n")
        last = position
    pieces.append(markdown[last:])
    result = "".join(pieces)
    for text in unplaced:
        result = f"{result.rstrip()}\n\n{text}\n"
    return result


def _find_tail(squashed: str, key: str, cursor: int) -> tuple[int, int] | None:
    """Find a tail of *key* in *squashed* at or after *cursor*.

    :returns: ``(start, length)`` of the match, or ``None``.
    """
    for size in _ANCHOR_TAILS:
        tail = key[-size:]
        start = squashed.find(tail, cursor)
        if start != -1:
            return start, len(tail)
    return None
