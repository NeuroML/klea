#!/usr/bin/env python3
"""
Check that the GPU can run torch before converting documents with Docling.

File: klea_utils/stores/gpu_check.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

logger = logging.getLogger(__name__)

#: Environment that makes Docling run on the CPU instead.
CPU_FLAGS = "DOCLING_DEVICE=cpu DOCLING_NUM_THREADS=16"

#: Seconds to wait for the probe (importing torch can be slow).
PROBE_TIMEOUT = 120

#: Probe exit code for "CUDA is reported but does not work".
_PROBE_FAILED = 3

#: Runs a tiny CUDA op.  A torch build without kernels for this GPU
#: reports CUDA as available but fails here (issue 123).
_PROBE = """
import sys
try:
    import torch
except ImportError:
    sys.exit(0)
if not (torch.backends.cuda.is_built() and torch.cuda.is_available()):
    sys.exit(0)
try:
    x = torch.ones(4, device="cuda")
    (x + x).cpu()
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


def check_gpu() -> None:
    """Fail early if Docling would pick a GPU that torch cannot use.

    Docling uses CUDA whenever torch reports it, so a torch build that
    does not support the GPU fails every file with a long traceback.
    The probe runs in a subprocess so the parent never loads torch or
    holds GPU memory.  It is skipped when ``DOCLING_DEVICE`` selects a
    non-CUDA device or no NVIDIA driver is found.  Problems with the
    probe itself are logged and ignored.

    :raises GpuUnusableError: if the GPU cannot run torch, with a hint
        to use the CPU instead
    """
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
        logger.debug(f"Skipping GPU check: {e}")
        return

    if result.returncode != _PROBE_FAILED:
        if result.returncode != 0:
            logger.debug(f"Skipping GPU check: probe exited {result.returncode}")
        return
    error = result.stderr.strip().splitlines()[-1] if result.stderr.strip() else ""
    raise GpuUnusableError(
        f"The GPU cannot run this torch build ({error or 'CUDA check failed'}). "
        f"Re-run on the CPU with: {CPU_FLAGS} klea-stores-create ..."
    )
