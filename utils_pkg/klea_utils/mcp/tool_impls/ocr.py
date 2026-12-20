#!/usr/bin/env python3
"""
Local OCR for image files read by the read_file tool.

File: klea_utils/mcp/tool_impls/ocr.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import importlib.util
import logging
import threading
from collections.abc import Sequence
from typing import Any

from klea_utils.mcp.errors import DocumentConversionError, OcrUnavailableError

logger = logging.getLogger(__name__)

#: Raster image suffixes read with OCR.  SVG is not listed: it is XML text and
#: is read as such.
IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"})

#: Engine settings.  rapidocr's default scales the *shorter* side up
#: to at least 736 px, so a wide image is enlarged several times over.
#: Capping the *longer* side at 2000 px (rapidocr's own input cap) gave the
#: same text on our test images, about 30% faster.  A lower cap (1536) lost
#: small text in large images.  rapidocr's own logs are limited to errors: it
#: logs the model paths on every start and warns on every image without text,
#: which image_to_text already reports.
_ENGINE_PARAMS = {
    "Det.limit_type": "max",
    "Det.limit_side_len": 2000,
    "Global.log_level": "error",
}

_MISSING_EXTRA = "Reading text from images needs the OCR extra: install klea_utils[ocr]"

#: One engine per process, created on the first image read and reused, since
#: loading the models is slow.  Each chat session runs its own bundled MCP
#: server process, so sessions never share an engine.
_ENGINE: Any = None
#: Guards creating the engine and calling it (see image_to_text).
_ENGINE_LOCK = threading.Lock()


def ocr_available() -> bool:
    """Return whether the OCR extra looks installed, without importing it.

    :returns: ``True`` when rapidocr can be found.
    """
    return importlib.util.find_spec("rapidocr") is not None


def is_image(suffix: str) -> bool:
    """Return whether *suffix* names an image file read with OCR.

    :param suffix: File extension, lower-cased and including the dot.
    :returns: ``True`` for a raster image suffix.
    """
    return suffix in IMAGE_SUFFIXES


def image_to_text(data: bytes) -> str:
    """Return the text found in an image, one detected line per line.

    :param data: Raw image file content.
    :returns: The recognised text.
    :raises OcrUnavailableError: when rapidocr or onnxruntime is missing.
    :raises DocumentConversionError: when the image cannot be read or no
        text is found in it.
    """
    engine = _get_engine()
    # rapidocr does not document thread safety, and each call keeps state on
    # the shared instance (RapidOCR.update_params writes the call's options,
    # TextDetector stores its preprocess op on self), so calls are serialised.
    with _ENGINE_LOCK:
        try:
            result = engine(data)
        except ImportError as exc:
            # rapidocr loads its inference engine on the first call, so a
            # missing onnxruntime only shows up here.
            logger.warning(f"OCR is unavailable: {exc}")
            raise OcrUnavailableError(_MISSING_EXTRA) from exc
        except Exception as exc:
            logger.warning(f"OCR failed: {exc!r}")
            raise DocumentConversionError(
                f"Could not read text from image: {type(exc).__name__}: {exc}"
            ) from exc

    boxes = result.boxes if result.boxes is not None else []
    texts = result.txts or ()
    lines = _group_lines(boxes, texts)
    logger.debug(f"{len(texts) = }\n{len(lines) = }")
    if not lines:
        raise DocumentConversionError("No text found in image")
    return "\n".join(lines)


def _get_engine() -> Any:
    """Create the rapidocr engine on first use and return it.

    :returns: The shared ``RapidOCR`` instance.
    :raises OcrUnavailableError: when rapidocr is missing.
    """
    global _ENGINE
    with _ENGINE_LOCK:
        if _ENGINE is None:
            try:
                # Lazy: rapidocr pulls in onnxruntime and OpenCV, which take a
                # few seconds to import; only image reads should pay for it,
                # and the [ocr] extra is optional.
                from rapidocr import RapidOCR

                _ENGINE = RapidOCR(params=_ENGINE_PARAMS)
            except ImportError as exc:
                logger.warning(f"OCR is unavailable: {exc}")
                raise OcrUnavailableError(_MISSING_EXTRA) from exc
            logger.info("Initialised the rapidocr engine")
    return _ENGINE


def _group_lines(boxes: Sequence[Any], texts: Sequence[str]) -> list[str]:
    """Join detected text boxes into lines in reading order.

    The detector can split one visual line into several boxes.  Boxes whose
    vertical centres fall within half a box height of a line's first box are
    put on that line, ordered left to right; lines are ordered top to bottom.

    :param boxes: One 4-point box per text, as ``[[x, y], ...]``.
    :param texts: Recognised text for each box.
    :returns: The text lines.
    """
    items = []
    for box, text in zip(boxes, texts):
        text = text.strip()
        if not text:
            continue
        ys = [point[1] for point in box]
        top, bottom = min(ys), max(ys)
        left = min(point[0] for point in box)
        items.append(((top + bottom) / 2, bottom - top, left, text))
    items.sort(key=lambda item: (item[0], item[2]))

    lines: list[list[tuple[float, str]]] = []
    anchor_centre = anchor_height = 0.0
    for centre, height, left, text in items:
        if lines and abs(centre - anchor_centre) <= max(anchor_height, height) / 2:
            lines[-1].append((left, text))
            continue
        lines.append([(left, text)])
        anchor_centre, anchor_height = centre, height
    return [" ".join(text for _left, text in sorted(line)) for line in lines]
