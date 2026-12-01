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


def _fake_torch(
    root: Path,
    cuda_available: bool = True,
    cuda_works: bool = True,
    capability: tuple[int, int] = (8, 6),
) -> None:
    """Write fake ``torch`` and ``torchvision`` packages for the probe."""
    (root / "torch").mkdir()
    (root / "torch" / "__init__.py").write_text(
        textwrap.dedent(
            f"""
            from types import SimpleNamespace

            __version__ = "2.9.0+cu130"
            version = SimpleNamespace(cuda="13.0")

            class _Tensor:
                def __matmul__(self, other):
                    return self

                def cpu(self):
                    return self

            def _make(*args, **kwargs):
                if not {cuda_works}:
                    raise RuntimeError({NO_KERNEL!r} + "\\nSearch for ...")
                return _Tensor()

            rand = tensor = _make
            float32 = "float32"
            cuda = SimpleNamespace(
                is_available=lambda: {cuda_available},
                get_device_name=lambda i: "Fake GPU",
                get_device_capability=lambda i: {capability!r},
            )
            """
        )
    )
    (root / "torchvision").mkdir()
    (root / "torchvision" / "__init__.py").write_text(
        "from types import SimpleNamespace\n"
        "ops = SimpleNamespace(nms=lambda boxes, scores, iou: boxes)\n"
    )


@pytest.fixture
def driver(monkeypatch):
    """Pretend an NVIDIA driver is installed and no device is forced."""
    monkeypatch.delenv("DOCLING_DEVICE", raising=False)
    monkeypatch.setattr(gpu_check, "_has_nvidia_driver", lambda: True)
    monkeypatch.setattr(gpu_check, "require_extra", lambda *a, **k: None)


def _use_fake_torch(monkeypatch, tmp_path, **kwargs):
    _fake_torch(tmp_path, **kwargs)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))


def _no_probe(*args, **kwargs):
    raise AssertionError("probe should not run")


def test_missing_torch_says_it_is_required(monkeypatch):
    """Without torch the check fails with the install hint."""
    import importlib.util

    find_spec = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *a: None if name == "torch" else find_spec(name, *a),
    )
    monkeypatch.setattr(gpu_check.subprocess, "run", _no_probe)

    with pytest.raises(ImportError, match=r"torch is required.*klea_utils\[ingest\]"):
        check_gpu()


@pytest.mark.parametrize("device", ["cpu", "mps", "CPU"])
def test_skipped_when_device_is_not_cuda(monkeypatch, driver, device):
    """A non-CUDA DOCLING_DEVICE skips the probe."""
    monkeypatch.setenv("DOCLING_DEVICE", device)
    monkeypatch.setattr(gpu_check.subprocess, "run", _no_probe)
    check_gpu()


def test_skipped_without_nvidia_driver(monkeypatch, driver):
    """No NVIDIA driver means no CUDA, so the probe is not run."""
    monkeypatch.setattr(gpu_check, "_has_nvidia_driver", lambda: False)
    monkeypatch.setattr(gpu_check.subprocess, "run", _no_probe)
    check_gpu()


@pytest.mark.parametrize("device", [None, "auto", "cuda", "cuda:1"])
def test_broken_gpu_raises_with_cpu_hint(monkeypatch, tmp_path, driver, device):
    """A GPU torch cannot run on stops with the CPU flags in the message."""
    if device:
        monkeypatch.setenv("DOCLING_DEVICE", device)
    _use_fake_torch(monkeypatch, tmp_path, cuda_works=False, capability=(6, 1))

    with pytest.raises(GpuUnusableError) as exc:
        check_gpu()

    message = str(exc.value)
    logger.info(message)
    assert NO_KERNEL in message
    assert CPU_FLAGS in message
    # The environment from the probe, like scripts/test_torch.py prints.
    assert "Fake GPU, compute capability 6.1" in message
    assert "torch 2.9.0+cu130, CUDA build 13.0" in message
    # One short line, not the traceback.
    assert "\n" not in message


def test_working_gpu_passes(monkeypatch, tmp_path, driver, caplog):
    """A GPU that runs the probe ops passes and logs what it found."""
    _use_fake_torch(monkeypatch, tmp_path)
    with caplog.at_level(logging.INFO, logger=gpu_check.__name__):
        check_gpu()
    assert "GPU check passed: Fake GPU, compute capability 8.6" in caplog.text
    assert "may still fail" not in caplog.text


def test_old_gpu_that_works_gets_a_warning(monkeypatch, tmp_path, driver, caplog):
    """Below compute capability 7.0 the layout model may still fail."""
    _use_fake_torch(monkeypatch, tmp_path, capability=(6, 1))
    with caplog.at_level(logging.WARNING, logger=gpu_check.__name__):
        check_gpu()
    assert "may still fail" in caplog.text
    assert CPU_FLAGS in caplog.text


def test_no_cuda_in_torch_passes_quietly(monkeypatch, tmp_path, driver, caplog):
    """A driver but a CPU-only torch: Docling uses the CPU, nothing to say."""
    _use_fake_torch(monkeypatch, tmp_path, cuda_available=False)
    with caplog.at_level(logging.INFO, logger=gpu_check.__name__):
        check_gpu()
    assert caplog.text == ""


def test_probe_problems_warn_and_continue(monkeypatch, driver, caplog):
    """A crashing or hanging probe warns but never blocks conversion."""

    def crash(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "OSError: libcuda broke")

    def hang(*args, **kwargs):
        raise subprocess.TimeoutExpired(sys.executable, 1)

    with caplog.at_level(logging.WARNING, logger=gpu_check.__name__):
        monkeypatch.setattr(gpu_check.subprocess, "run", crash)
        check_gpu()
        assert "Could not check the GPU (probe exited 1: OSError" in caplog.text

        caplog.clear()
        monkeypatch.setattr(gpu_check.subprocess, "run", hang)
        check_gpu()
        assert "Could not check the GPU" in caplog.text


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
