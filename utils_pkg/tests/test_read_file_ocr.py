#!/usr/bin/env python3
"""
Tests for reading image files with OCR in ``read_file``.

Tests that run the real OCR engine skip when the ``ocr`` extra is not
installed; the rest stub the engine or test the pure helpers.

File: tests/test_read_file_ocr.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
import sys
from collections import OrderedDict
from pathlib import Path

import pytest
from klea_utils.mcp.tool_impls import ocr as ocr_module
from klea_utils.mcp.tool_impls import read_file as read_file_module
from klea_utils.mcp.tool_impls.ocr import _group_lines
from klea_utils.mcp.tool_impls.read_file import _should_convert, read_file

logger = logging.getLogger(__name__)

LINES = ["Membrane potential of the cell", "Spike rate 12 Hz at 4 nA"]


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch):
    """Give each test a fresh, empty conversion cache."""
    monkeypatch.setattr(read_file_module, "_CONVERT_CACHE", OrderedDict())


def write_image(directory: Path, name: str, lines: list[str]) -> Path:
    """Draw *lines* of black text on a white image saved as *name*."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (900, 80 + 70 * len(lines)), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=36)
    for index, line in enumerate(lines):
        draw.text((40, 40 + 70 * index), line, fill="black", font=font)
    path = directory / name
    image.save(path)
    return path


def squash(text: str) -> str:
    """Drop whitespace and case so OCR spacing differences do not matter."""
    return "".join(text.split()).lower()


@pytest.mark.parametrize("name", ["figure.png", "figure.jpg"])
def test_image_text_is_read(tmp_path, name):
    pytest.importorskip("rapidocr")
    path = write_image(tmp_path, name, LINES)
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["error"] == ""
    assert result["total_lines"] == len(LINES)
    for line in LINES:
        assert squash(line) in squash(result["content"])


def test_blank_image_reports_no_text(tmp_path):
    pytest.importorskip("rapidocr")
    path = write_image(tmp_path, "blank.png", [])
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["content"] == ""
    assert result["error"] == "No text found in image"


def test_unreadable_image_reports_an_error(tmp_path):
    pytest.importorskip("rapidocr")
    path = tmp_path / "broken.png"
    path.write_bytes(b"not an image")
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["content"] == ""
    assert result["error"].startswith("Could not read text from image")


def test_missing_ocr_extra_names_the_extra(tmp_path, monkeypatch):
    path = tmp_path / "figure.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setitem(sys.modules, "rapidocr", None)
    monkeypatch.setattr(ocr_module, "_ENGINE", None)
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["content"] == ""
    assert "klea_utils[ocr]" in result["error"]


def test_missing_inference_engine_names_the_extra(tmp_path, monkeypatch):
    def engine_without_onnxruntime(data):
        raise ImportError("onnxruntime is not installed.")

    path = tmp_path / "figure.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(ocr_module, "_ENGINE", engine_without_onnxruntime)
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["content"] == ""
    assert "klea_utils[ocr]" in result["error"]


def test_images_convert_without_anydoc(monkeypatch):
    monkeypatch.setitem(sys.modules, "anydoc", None)
    monkeypatch.setattr(read_file_module, "_ANYDOC_AVAILABLE", None)
    assert _should_convert(".png")
    assert _should_convert(".tiff")


def test_svg_is_read_as_text(tmp_path):
    path = tmp_path / "plot.svg"
    path.write_text('<svg><text x="5" y="30">Spike rate (Hz)</text></svg>\n')
    result = read_file(str(path), project_root=str(tmp_path))
    logger.debug(f"{result = }")
    assert result["error"] == ""
    assert "Spike rate (Hz)" in result["content"]


def test_ocr_result_is_cached(tmp_path, monkeypatch):
    calls = []

    def fake_ocr(data: bytes) -> str:
        calls.append(len(data))
        return "line one\nline two"

    monkeypatch.setattr(read_file_module, "image_to_text", fake_ocr)
    path = tmp_path / "figure.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    first = read_file(str(path), project_root=str(tmp_path))
    second = read_file(str(path), offset=2, project_root=str(tmp_path))
    assert first["content"] == "1: line one\n2: line two"
    assert second["content"] == "2: line two"
    assert len(calls) == 1


def box(left: float, top: float, right: float, bottom: float) -> list:
    """Return a 4-point box with the given edges."""
    return [[left, top], [right, top], [right, bottom], [left, bottom]]


def test_group_lines_joins_split_boxes_left_to_right():
    boxes = [box(300, 12, 500, 40), box(10, 10, 280, 42), box(10, 60, 400, 90)]
    texts = ["12 Hz", "Spike rate", "second line"]
    assert _group_lines(boxes, texts) == ["Spike rate 12 Hz", "second line"]


def test_group_lines_orders_top_to_bottom_and_skips_blanks():
    boxes = [box(10, 100, 200, 130), box(10, 10, 200, 40), box(10, 50, 200, 80)]
    texts = ["third", "first", "  "]
    assert _group_lines(boxes, texts) == ["first", "third"]
