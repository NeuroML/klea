#!/usr/bin/env python3
"""
Check that the GPU can run torch before converting documents with Docling.

File: klea_utils/stores/gpu_check.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

from ..imports import require_extra

logger = logging.getLogger(__name__)

#: Environment that makes Docling run on the CPU instead.
CPU_FLAGS = "DOCLING_DEVICE=cpu DOCLING_NUM_THREADS=16"

#: Seconds to wait for the probe (importing torch can be slow).
PROBE_TIMEOUT = 120

#: Lowest compute capability the Docling layout model's Triton kernels
#: support (see docs/troubleshooting.rst).
MIN_CAPABILITY = (7, 0)

#: Probe exit code for "CUDA is reported but does not work".
_PROBE_FAILED = 3

#: Same checks as scripts/test_torch.py: a real matmul, and torchvision's
#: nms when installed, since a build without kernels for this GPU still
#: reports CUDA as available (issue 123).  Prints the environment as JSON.
_PROBE = """
import json
import sys

import torch

if not torch.cuda.is_available():
    sys.exit(0)
info = {
    "torch": torch.__version__,
    "cuda": torch.version.cuda,
    "device": torch.cuda.get_device_name(0),
    "capability": list(torch.cuda.get_device_capability(0)),
}
print(json.dumps(info))
try:
    a = torch.rand(64, 64, device="cuda")
    (a @ a).cpu()
    try:
        import torchvision
    except ImportError:
        torchvision = None
    if torchvision is not None:
        boxes = torch.tensor(
            [[0, 0, 10, 10], [5, 5, 15, 15]], dtype=torch.float32, device="cuda"
        )
        scores = torch.tensor([0.9, 0.8], device="cuda")
        torchvision.ops.nms(boxes, scores, 0.5).cpu()
except Exception as e:
    print(f"{type(e).__name__}: {e}".splitlines()[0], file=sys.stderr)
    sys.exit(3)
"""


class GpuUnusableError(RuntimeError):
    """The GPU is detected but torch cannot run on it."""


def _has_nvidia_driver() -> bool:
    """Return whether an NVIDIA driver looks installed (cheap check)."""
    return (
        Path("/proc/driver/nvidia/version").exists()
        or shutil.which("nvidia-smi") is not None
    )


def _describe(info: dict) -> str:
    """Format the probe's environment info for a log line."""
    major, minor = info["capability"]
    return (
        f"{info['device']}, compute capability {major}.{minor}, "
        f"torch {info['torch']}, CUDA build {info['cuda']}"
    )


def check_gpu() -> None:
    """Fail early if Docling would pick a GPU that torch cannot use.

    Docling uses CUDA whenever torch reports it, so a torch build that
    does not support the GPU fails every file with a long traceback.
    The probe runs in a subprocess so the parent never loads torch or
    holds GPU memory.  It is skipped when ``DOCLING_DEVICE`` selects a
    non-CUDA device or no NVIDIA driver is found.

    If the probe itself cannot run, a warning is logged and conversion
    goes ahead: the GPU state is unknown, not known to be broken.

    :raises ImportError: if torch is not installed
    :raises GpuUnusableError: if the GPU cannot run torch, with a hint
        to use the CPU instead
    """
    require_extra("torch", "ingest")

    device = os.environ.get("DOCLING_DEVICE", "auto").strip().lower()
    if device != "auto" and not device.startswith("cuda"):
        return
    if not _has_nvidia_driver():
        return

    try:
        result = subprocess.run(
            [sys.executable, "-c", _PROBE],
            check=False,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        logger.warning(f"Could not check the GPU ({e}); continuing")
        return

    try:
        info = json.loads(result.stdout.strip().splitlines()[0])
    except (IndexError, ValueError):
        info = None
    error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""

    if result.returncode == 0:
        if info is None:
            # torch reports no CUDA, so Docling will use the CPU.
            return
        logger.info(f"GPU check passed: {_describe(info)}")
        if tuple(info["capability"]) < MIN_CAPABILITY:
            logger.warning(
                f"Compute capability is below "
                f"{MIN_CAPABILITY[0]}.{MIN_CAPABILITY[1]}, so the Docling "
                f"layout model may still fail on this GPU.  If it does, "
                f"re-run with: {CPU_FLAGS}"
            )
        return

    if result.returncode != _PROBE_FAILED:
        logger.warning(
            f"Could not check the GPU (probe exited {result.returncode}: "
            f"{error or 'no output'}); continuing.  See 'PyTorch / CUDA' "
            f"in the install docs to check the torch build"
        )
        return

    found = f" on {_describe(info)}" if info else ""
    raise GpuUnusableError(
        f"The GPU cannot run this torch build{found} ({error or 'CUDA check failed'}). "
        f"Re-run on the CPU with: {CPU_FLAGS} klea-stores-create ..., "
        f"or install a torch build for this GPU (see 'PyTorch / CUDA' in the "
        f"install docs)"
    )
