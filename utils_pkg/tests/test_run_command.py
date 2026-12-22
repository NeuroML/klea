#!/usr/bin/env python3
"""
Tests for the run_command shell execution implementation (ADR-0038).

File: tests/test_run_command.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import asyncio
import logging
import os
import signal
import sys
from pathlib import Path

import pytest
from klea_utils.mcp.tool_impls import run_command as run_command_module
from klea_utils.mcp.tool_impls.run_command import (
    DEFAULT_MAX_TIMEOUT_SECONDS,
    MAX_TIMEOUT_ENV_VAR,
    max_timeout_seconds,
    run_command,
)


def _python_command(code: str) -> str:
    """Return a shell command that runs *code* with the test interpreter.

    Double quotes are the only quoting both POSIX ``sh`` and ``cmd.exe``
    understand, so *code* must not contain double quotes, ``$`` or backticks.
    """
    return f'"{sys.executable}" -c "{code}"'


OUT_ERR_EXIT_1 = _python_command(
    "import sys; print('out'); print('err', file=sys.stderr); sys.exit(1)"
)
PRINT_CWD = _python_command("import os; print(os.getcwd())")


async def test_runs_command_and_captures_output(tmp_path):
    result = await run_command(
        "echo hello", working_directory=str(tmp_path), project_root=str(tmp_path)
    )
    assert result["returncode"] == 0
    assert "hello" in result["stdout"]
    assert result["error"] == ""
    assert result["working_directory"] == str(tmp_path.resolve())


async def test_nonzero_exit_is_a_normal_result(tmp_path):
    """A non-zero exit is reported via ``returncode``, not as an error.

    Many tools signal conditions with exit codes (``diff`` = 1, ``grep`` = 1
    on no match, a failing test), so the command result is returned normally
    and the caller judges it (ADR-0038).
    """
    result = await run_command(
        "exit 3", working_directory=str(tmp_path), project_root=str(tmp_path)
    )
    assert result["returncode"] == 3
    assert result["error"] == ""
    assert result["stdout"] == ""


async def test_nonzero_exit_keeps_output(tmp_path):
    """A command that writes output and exits non-zero still returns it."""
    result = await run_command(
        OUT_ERR_EXIT_1,
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
    )
    assert result["returncode"] == 1
    assert result["error"] == ""
    assert "out" in result["stdout"]
    assert "err" in result["stderr"]


async def test_display_shell_block_includes_command_output_and_exit(tmp_path):
    """The chat display is one text/x-shell block with command/output/exit."""
    result = await run_command(
        OUT_ERR_EXIT_1,
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
    )
    display = result["display"]
    assert display["mime"] == "text/x-shell"
    assert display["data"].splitlines()[0] == f"$ {OUT_ERR_EXIT_1}"
    assert "out" in display["data"]
    assert "--- stderr ---" in display["data"]
    assert "err" in display["data"]
    assert display["data"].rstrip().endswith("[exit 1]")
    assert display["meta"] == {
        "command": OUT_ERR_EXIT_1,
        "returncode": 1,
    }


async def test_display_silent_success_has_no_block(tmp_path):
    """A command with no output and a zero exit produces no chat block."""
    result = await run_command(
        "true", working_directory=str(tmp_path), project_root=str(tmp_path)
    )
    assert result["returncode"] == 0
    assert result["display"] is None


async def test_display_nonzero_exit_without_output(tmp_path):
    """A silent non-zero exit still produces a block, so it is visible."""
    result = await run_command(
        "exit 3", working_directory=str(tmp_path), project_root=str(tmp_path)
    )
    display = result["display"]
    assert display["mime"] == "text/x-shell"
    assert display["data"] == "$ exit 3\n[exit 3]"
    assert display["meta"]["returncode"] == 3


async def test_display_error_is_shown(tmp_path):
    """A call-level error (invalid cwd) is shown in the block."""
    root = tmp_path / "root"
    root.mkdir()
    not_a_dir = root / "file.txt"
    not_a_dir.write_text("x")
    result = await run_command(
        "pwd", working_directory=str(not_a_dir), project_root=str(root)
    )
    display = result["display"]
    assert display["mime"] == "text/x-shell"
    assert "--- error ---" in display["data"]
    assert display["meta"]["returncode"] is None


async def test_working_directory_used(tmp_path):
    sub = tmp_path / "sub"
    sub.mkdir()
    result = await run_command(
        PRINT_CWD, working_directory=str(sub), project_root=str(tmp_path)
    )
    assert result["returncode"] == 0
    assert str(sub.resolve()) in result["stdout"]


async def test_default_working_directory_is_project_root(tmp_path):
    result = await run_command(PRINT_CWD, project_root=str(tmp_path))
    assert result["returncode"] == 0
    assert str(tmp_path.resolve()) in result["stdout"]


async def test_working_directory_must_be_directory(tmp_path):
    """A file as working_directory is a non-halting error, not an exception."""
    a_file = tmp_path / "file.txt"
    a_file.write_text("x")
    result = await run_command(
        "pwd", working_directory=str(a_file), project_root=str(tmp_path)
    )
    assert result["returncode"] is None
    assert "not a directory" in result["error"].lower()


async def test_empty_command_rejected(tmp_path):
    result = await run_command("   ", project_root=str(tmp_path))
    assert result["returncode"] is None
    assert result["error"]


async def test_timeout_kills_command(tmp_path):
    result = await run_command(
        "sleep 5",
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=1.0,
    )
    assert result["returncode"] is None
    assert "timed out" in result["error"]


#: Grandchild that ignores SIGTERM and appends a byte to a file every 50 ms
#: for up to 30 s, so a test can tell whether it is still alive on any OS.
_HEARTBEAT = """\
import signal, sys, time

signal.signal(signal.SIGTERM, signal.SIG_IGN)
end = time.monotonic() + 30
while time.monotonic() < end:
    with open(sys.argv[1], "ab") as f:
        f.write(b".")
    time.sleep(0.05)
"""

#: Child that starts the heartbeat grandchild, then waits.  The grandchild
#: gets no pipes: holding the command's stdout would keep ``run_command``
#: waiting until it exits by itself, hiding a grandchild that was not killed.
_PARENT = """\
import subprocess, sys, time

subprocess.Popen(
    [sys.executable, sys.argv[1], sys.argv[2]],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
time.sleep(30)
"""


def _tree_command(tmp_path) -> tuple[str, Path]:
    """Return a command that starts a shell, a child and a grandchild.

    :returns: the command and the file the grandchild keeps writing to.
    """
    heartbeat = tmp_path / "heartbeat.py"
    heartbeat.write_text(_HEARTBEAT)
    parent = tmp_path / "parent.py"
    parent.write_text(_PARENT)
    beat = tmp_path / "beat"
    command = f'"{sys.executable}" "{parent}" "{heartbeat}" "{beat}"'
    return command, beat


async def _wait_for_beat(beat: Path) -> None:
    """Wait until the grandchild has started writing."""
    for _ in range(400):
        if beat.exists() and beat.stat().st_size:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("grandchild never started")


async def _stopped(beat: Path) -> bool:
    """Return whether the grandchild has stopped writing, so it is dead."""
    await asyncio.sleep(0.3)
    size = beat.stat().st_size
    await asyncio.sleep(0.5)
    return beat.stat().st_size == size


async def test_timeout_kills_sigterm_ignoring_grandchild(tmp_path):
    """A grandchild that ignores SIGTERM is still killed on timeout.

    The child exits on SIGTERM but the grandchild ignores it, so on POSIX the
    tool has to escalate to SIGKILL for the whole process group.  On Windows
    the grandchild is in the command's job object (#203).
    """
    command, beat = _tree_command(tmp_path)
    result = await run_command(
        command,
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=5.0,
    )
    assert result["returncode"] is None
    assert "timed out" in result["error"]
    assert beat.exists(), "grandchild never started"
    assert await _stopped(beat), "grandchild survived the timeout kill"


async def test_cancellation_kills_process_tree(tmp_path):
    """Cancelling ``run_command`` kills the command and its children.

    A client-side call timeout (or graph cancellation) cancels the coroutine
    while it is awaiting the child; the whole tree must still be terminated
    instead of leaking.
    """
    command, beat = _tree_command(tmp_path)
    task = asyncio.create_task(
        run_command(
            command,
            working_directory=str(tmp_path),
            project_root=str(tmp_path),
            timeout_seconds=30.0,
        )
    )
    await _wait_for_beat(beat)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await _stopped(beat), "grandchild survived cancellation"


@pytest.fixture
def fake_jobs(monkeypatch):
    """Take the Windows path with the SDK's job helpers faked.

    A suspended start is faked with SIGSTOP and resuming with SIGCONT, so a
    command that is never resumed hangs.  The fake terminate kills the process
    group, so nothing leaks on POSIX.
    """
    from mcp.os.win32 import utilities as win32

    calls: list[tuple[str, object]] = []
    job = object()
    real_start = run_command_module._start_shell

    async def start(command, cwd, *, suspended=False):
        process = await real_start(command, cwd)
        if suspended:
            os.killpg(process.pid, signal.SIGSTOP)
        calls.append(("start suspended" if suspended else "start", process))
        return process

    def assign(process, created):
        calls.append(("assign", process))
        assert created is job

    def resume(process):
        calls.append(("resume", process))
        os.killpg(process.pid, signal.SIGCONT)

    async def terminate(process):
        calls.append(("terminate", process))
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)

    monkeypatch.setattr(run_command_module, "_WINDOWS", True)
    monkeypatch.setattr(run_command_module, "_start_shell", start)
    monkeypatch.setattr(win32, "_create_job_object", lambda: job)
    monkeypatch.setattr(win32, "_maybe_assign_process_to_job", assign)
    monkeypatch.setattr(win32, "_resume_process", resume)
    monkeypatch.setattr(win32, "terminate_windows_process_tree", terminate)
    monkeypatch.setattr(
        win32, "close_process_job", lambda process: calls.append(("close", process))
    )
    return calls


posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="fakes the Windows path with POSIX signals"
)


def _names(calls) -> list[str]:
    return [name for name, _ in calls]


@posix_only
async def test_windows_command_joins_its_job_before_it_runs(tmp_path, fake_jobs):
    """On Windows the shell starts suspended, joins a job, then resumes.

    The job is closed once the command finishes.
    """
    result = await run_command(
        "echo hi",
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=5.0,
    )
    assert result["returncode"] == 0
    assert "hi" in result["stdout"]
    assert _names(fake_jobs) == ["start suspended", "assign", "resume", "close"]
    assert len({id(process) for _, process in fake_jobs}) == 1


@posix_only
async def test_windows_timeout_terminates_the_job(tmp_path, fake_jobs):
    """On Windows a timeout terminates the job instead of a process group."""
    result = await run_command(
        "sleep 30",
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=0.5,
    )
    assert "timed out" in result["error"]
    assert _names(fake_jobs) == ["start suspended", "assign", "resume", "terminate"]
    assert len({id(process) for _, process in fake_jobs}) == 1


@posix_only
async def test_windows_failed_resume_runs_the_command_once(
    tmp_path, fake_jobs, monkeypatch, caplog
):
    """If Windows will not resume the shell, it is killed and started again.

    The killed shell never ran, so the command runs exactly once, in a job.
    """
    from mcp.os.win32 import utilities as win32

    def refuse(process):
        fake_jobs.append(("resume", process))
        raise PermissionError("resume refused")

    monkeypatch.setattr(win32, "_resume_process", refuse)
    ran = tmp_path / "ran"
    command = _python_command(
        f"import time; time.sleep(1); open(r'{ran}', 'a').write('x')"
    )
    with caplog.at_level(logging.WARNING):
        result = await run_command(
            command,
            working_directory=str(tmp_path),
            project_root=str(tmp_path),
            timeout_seconds=10.0,
        )
    assert result["returncode"] == 0
    assert ran.read_text() == "x"
    assert _names(fake_jobs) == [
        "start suspended",
        "assign",
        "resume",
        "terminate",
        "start",
        "assign",
        "close",
    ]
    first, second = fake_jobs[0][1], fake_jobs[4][1]
    assert first is not second
    assert all(process is first for _, process in fake_jobs[:4])
    assert all(process is second for _, process in fake_jobs[4:])
    assert "starting it again unsuspended" in caplog.text


async def test_suspended_start_passes_the_windows_flag(tmp_path, monkeypatch):
    """Only a suspended start asks for CREATE_SUSPENDED."""
    seen: list[dict] = []

    async def fake_shell(command, **kwargs):
        seen.append(kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_shell", fake_shell)
    await run_command_module._start_shell("x", tmp_path, suspended=True)
    await run_command_module._start_shell("x", tmp_path)
    assert seen[0]["creationflags"] == 0x00000004
    assert seen[1]["creationflags"] == 0


async def test_output_truncated(tmp_path):
    command = _python_command("print('x' * 1000)")
    result = await run_command(
        command,
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        max_output_chars=100,
    )
    assert result["returncode"] == 0
    assert result["truncated"] is True
    assert len(result["stdout"]) == 100


async def test_stdin_is_closed(tmp_path):
    """``cat`` with no stdin returns at EOF instead of blocking to timeout."""
    result = await run_command(
        "cat",
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=5.0,
    )
    assert result["returncode"] == 0
    assert result["stdout"] == ""


async def test_timeout_above_ceiling_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv(MAX_TIMEOUT_ENV_VAR, "2")
    result = await run_command(
        "echo hi",
        working_directory=str(tmp_path),
        project_root=str(tmp_path),
        timeout_seconds=10.0,
    )
    assert result["returncode"] is None
    assert MAX_TIMEOUT_ENV_VAR in result["error"]


def test_max_timeout_env_override(monkeypatch):
    monkeypatch.setenv(MAX_TIMEOUT_ENV_VAR, "1234")
    assert max_timeout_seconds() == 1234.0


def test_max_timeout_invalid_env_falls_back(monkeypatch, caplog):
    monkeypatch.setenv(MAX_TIMEOUT_ENV_VAR, "not-a-number")
    with caplog.at_level(logging.WARNING):
        assert max_timeout_seconds() == DEFAULT_MAX_TIMEOUT_SECONDS
    assert MAX_TIMEOUT_ENV_VAR in caplog.text


def test_max_timeout_non_finite_env_falls_back(monkeypatch, caplog):
    """``float`` accepts inf/nan; the ceiling must not."""
    for raw in ("inf", "-inf", "nan"):
        monkeypatch.setenv(MAX_TIMEOUT_ENV_VAR, raw)
        with caplog.at_level(logging.WARNING):
            assert max_timeout_seconds() == DEFAULT_MAX_TIMEOUT_SECONDS


def test_max_timeout_default(monkeypatch):
    monkeypatch.delenv(MAX_TIMEOUT_ENV_VAR, raising=False)
    assert max_timeout_seconds() == DEFAULT_MAX_TIMEOUT_SECONDS
