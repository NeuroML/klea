# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Portable cross-process file locking for the evaluation run index.

The evaluation run index is read and rewritten by several processes, so
writers must serialise their updates.  This module exposes
:func:`index_lock`, a context manager that takes a blocking, exclusive
file lock on a sidecar lock file derived from the index path
(``<index>.lock``).

The implementation is deliberately portable:

* on POSIX it uses ``fcntl.flock(fd, LOCK_EX)``;
* on Windows it uses ``msvcrt.locking(fd, LK_LOCK, 1)`` at offset ``0``;
* if neither ``fcntl`` nor ``msvcrt`` can be imported the lock is skipped
  and a warning is logged instead of failing the caller.

The lock file is opened with ``O_RDWR | O_CREAT`` and mode ``0o644`` (never
``O_EXCL``) and is never unlinked, so every process agrees on the same path
and there is no window in which one process locks a file that another has
just removed.  The lock is always released in a ``try``/``finally`` block.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Union

__all__ = ["index_lock", "lock_path_for", "run_lock", "run_lock_path_for"]

logger = logging.getLogger(__name__)

PathLike = Union[str, "os.PathLike[str]"]

try:  # pragma: no cover - platform specific import
    import fcntl as _fcntl
except ImportError:  # pragma: no cover - platform specific import
    _fcntl = None  # type: ignore[assignment]

try:  # pragma: no cover - platform specific import
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover - platform specific import
    _msvcrt = None  # type: ignore[assignment]


def lock_path_for(index_path: PathLike) -> Path:
    """Return the sidecar lock file path derived from ``index_path``.

    Args:
        index_path: Path of the index file that is being protected.

    Returns:
        The ``<index>.lock`` path next to the index file.
    """
    index = Path(index_path)
    lock_path = index.with_name(index.name + ".lock")
    logger.debug("Derived lock path %s from index %s", lock_path, index)
    return lock_path


def _acquire(fd: int, lock_path: Path) -> None:
    """Take a blocking exclusive lock on ``fd``.

    Args:
        fd: File descriptor of the opened lock file.
        lock_path: Lock file path, used for logging only.
    """
    if os.name == "nt" and _msvcrt is not None:  # pragma: no cover - windows
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_LOCK, 1)
        logger.debug("Acquired Windows exclusive lock on %s", lock_path)
        return

    if _fcntl is not None:  # pragma: no cover - posix
        _fcntl.flock(fd, _fcntl.LOCK_EX)
        logger.debug("Acquired POSIX exclusive lock on %s", lock_path)
        return

    logger.warning(
        "Neither fcntl nor msvcrt is available; proceeding without a "
        "cross-process lock on %s",
        lock_path,
    )


def _release(fd: int, lock_path: Path) -> None:
    """Release the lock held on ``fd``, ignoring platforms without a lock.

    Args:
        fd: File descriptor of the opened lock file.
        lock_path: Lock file path, used for logging only.
    """
    if os.name == "nt" and _msvcrt is not None:  # pragma: no cover - windows
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        logger.debug("Released Windows exclusive lock on %s", lock_path)
        return

    if _fcntl is not None:  # pragma: no cover - posix
        _fcntl.flock(fd, _fcntl.LOCK_UN)
        logger.debug("Released POSIX exclusive lock on %s", lock_path)
        return


@contextmanager
def index_lock(index_path: PathLike) -> Generator[Path]:
    """Hold a blocking, exclusive cross-process lock for the run index.

    The lock file is created if it does not exist and is never unlinked.
    The lock is always released when the context manager exits, whether
    normally or through an exception.

    Args:
        index_path: Path of the index file that is being protected.

    Yields:
        The lock file path that is currently held.
    """
    lock_path = lock_path_for(index_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    logger.debug("Opening lock file %s", lock_path)

    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    acquired = False
    try:
        _acquire(fd, lock_path)
        acquired = True
        try:
            yield lock_path
        finally:
            _release(fd, lock_path)
    finally:
        if not acquired:
            logger.debug("Lock on %s was not acquired; closing file", lock_path)
        os.close(fd)
        logger.debug("Closed lock file %s", lock_path)


def run_lock_path_for(run_dir: PathLike) -> Path:
    """Return the lock path shared by all writers of a single run.

    Convention: the lock file sits next to the run directory and is named
    ``<run name>.run.lock`` (for example ``runs/42`` maps to
    ``runs/42.run.lock``).  Always derive the path through this helper
    instead of building the name by hand, so every writer agrees on the
    same lock file.
    """
    run = Path(run_dir)
    lock_path = run.with_name(run.name + ".run.lock")
    logger.debug(f"{run_dir = }, {lock_path = }")
    return lock_path


@contextmanager
def run_lock(run_dir: PathLike) -> Generator[Path]:
    """Acquire the shared per-run lock and yield its lock path.

    Delegates to :func:`index_lock`, so the same degraded fallback applies
    when the platform cannot provide an advisory lock.
    """
    with index_lock(run_lock_path_for(run_dir)) as lock_path:
        yield lock_path
