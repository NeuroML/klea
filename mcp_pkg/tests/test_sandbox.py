#!/usr/bin/env python3
"""
Tests for the local sandbox.

File: mcp_pkg/tests/test_sandbox.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import os
from pathlib import Path

import pytest
from neuroml_mcp.tools.sandbox.local import LocalSandbox
from neuroml_mcp.tools.sandbox.sandbox import RunCommand, RunPythonCode


async def test_run_python_code_runs_the_code():
    """The code is written out before python runs it."""
    result = await LocalSandbox(".").run(RunPythonCode(code="print('hello')"))
    assert result.returncode == 0
    assert result.stdout == "hello\n"


async def _wait_for_pid(pid_file: Path) -> int:
    async with asyncio.timeout(10):
        while not pid_file.exists() or not pid_file.read_text().strip():
            await asyncio.sleep(0.05)
    return int(pid_file.read_text())


def _is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("kind", ["python", "command"])
async def test_cancel_kills_the_process(tmp_path, kind):
    """Cancelling the tool also stops the process it started (issue 254)."""
    pid_file = tmp_path / "pid"
    if kind == "python":
        request = RunPythonCode(
            code=(
                "import os, pathlib, time\n"
                f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
                "time.sleep(30)\n"
            )
        )
    else:
        request = RunCommand(command=[f"echo $$ > {pid_file}; exec sleep 30"])

    task = asyncio.create_task(LocalSandbox(".").run(request))
    pid = await _wait_for_pid(pid_file)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _is_running(pid)
