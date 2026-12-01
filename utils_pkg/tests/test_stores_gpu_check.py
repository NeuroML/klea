#!/usr/bin/env python3
"""
Tests for the GPU check run before Docling conversion.

File: tests/test_stores_gpu_check.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from klea_utils.stores import gpu_check
from klea_utils.stores.gpu_check import CPU_FLAGS, GpuUnusableError, check_gpu

logger = logging.getLogger(__name__)

#: Error torch raises on a GPU its build has no kernels for (issue 123).
NO_KERNEL = "CUDA error: no kernel image is available for execution on the device"


def _fake_torch(root: Path, cuda_works: bool) -> None:
    """Write a fake ``torch`` package that reports CUDA as available."""
    pkg = root / "torch"
    pkg.mkdir()
    ones = (
        "    return _Tensor([1] * n)"
        if cuda_works
        else f"    raise RuntimeError({NO_KERNEL!r} + '\\nSearch for ...')"
    )
    (pkg / "__init__.py").write_text(
        textwrap.dedent(
            """
            from types import SimpleNamespace

            class _Tensor(list):
                def __add__(self, other):
                    return self

                def cpu(self):
                    return self

            def ones(n, device=None):
            """
        )
        + ones
        + textwrap.dedent(
            """

            backends = SimpleNamespace(cuda=SimpleNamespace(is_built=lambda: True))
            cuda = SimpleNamespace(is_available=lambda: True)
            """
        )
    )


@pytest.fixture
def driver(monkeypatch):
    """Pretend an NVIDIA driver is installed and no device is forced."""
    monkeypatch.delenv("DOCLING_DEVICE", raising=False)
    monkeypatch.setattr(gpu_check, "_has_nvidia_driver", lambda: True)


def _no_probe(*args, **kwargs):
    raise AssertionError("probe should not run")


@pytest.mark.parametrize("device", ["cpu", "mps", "CPU"])
def test_skipped_when_device_is_not_cuda(monkeypatch, device):
    """A non-CUDA DOCLING_DEVICE skips the probe."""
    monkeypatch.setenv("DOCLING_DEVICE", device)
    monkeypatch.setattr(gpu_check, "_has_nvidia_driver", lambda: True)
    monkeypatch.setattr(gpu_check.subprocess, "run", _no_probe)
    check_gpu()


def test_skipped_without_nvidia_driver(monkeypatch):
    """No NVIDIA driver means no CUDA, so the probe is not run."""
    monkeypatch.delenv("DOCLING_DEVICE", raising=False)
    monkeypatch.setattr(gpu_check, "_has_nvidia_driver", lambda: False)
    monkeypatch.setattr(gpu_check.subprocess, "run", _no_probe)
    check_gpu()


@pytest.mark.parametrize("device", [None, "auto", "cuda", "cuda:1"])
def test_broken_gpu_raises_with_cpu_hint(monkeypatch, tmp_path, driver, device):
    """A GPU torch cannot run on stops with the CPU flags in the message."""
    if device:
        monkeypatch.setenv("DOCLING_DEVICE", device)
    _fake_torch(tmp_path, cuda_works=False)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))

    with pytest.raises(GpuUnusableError) as exc:
        check_gpu()

    message = str(exc.value)
    logger.info(message)
    assert NO_KERNEL in message
    assert CPU_FLAGS in message
    # One short line, not the traceback.
    assert "\n" not in message


def test_working_gpu_passes(monkeypatch, tmp_path, driver):
    """A GPU that runs the probe op does not raise."""
    _fake_torch(tmp_path, cuda_works=True)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    check_gpu()


def test_probe_problems_are_ignored(monkeypatch, driver):
    """A crashing or hanging probe never blocks conversion."""

    def crash(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "Traceback ...")

    monkeypatch.setattr(gpu_check.subprocess, "run", crash)
    check_gpu()

    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(sys.executable, 1)

    monkeypatch.setattr(gpu_check.subprocess, "run", hang)
    check_gpu()


def test_chunk_all_stops_before_spawning_workers(monkeypatch, tmp_path):
    """chunk_all raises the hint before any worker is spawned."""
    from klea_utils.stores.ingestion import StoresBuilder

    (tmp_path / "test.md").write_text("# Title\n\nSome text.\n")

    def broken_gpu():
        raise GpuUnusableError(f"bad GPU, use {CPU_FLAGS}")

    monkeypatch.setattr(gpu_check, "check_gpu", broken_gpu)
    monkeypatch.setattr(StoresBuilder, "_dispatch_conversion_batches", _no_probe)

    builder = StoresBuilder(embedding_model="", logger=logger, do_ocr=False)
    with pytest.raises(GpuUnusableError):
        builder.chunk_all(tmp_path)


def test_chunk_command_prints_one_line_hint(monkeypatch, tmp_path):
    """The chunk command exits 1 with the hint instead of a traceback."""
    pytest.importorskip("docling")
    from klea_utils.ui.stores_create import app
    from typer.testing import CliRunner

    (tmp_path / "test.md").write_text("# Title\n\nSome text.\n")

    def broken_gpu():
        raise GpuUnusableError(f"bad GPU, use {CPU_FLAGS}")

    monkeypatch.setattr(gpu_check, "check_gpu", broken_gpu)

    result = CliRunner().invoke(app, ["chunk", str(tmp_path)])
    output = result.output + (result.stderr if result.stderr_bytes else "")
    logger.info(output)
    assert result.exit_code == 1
    assert "Traceback" not in output
