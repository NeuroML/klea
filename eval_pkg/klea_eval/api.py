# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Read and inspect API over stored evaluation runs, plus retention (P8).

The module is the read/inspect surface of the ADR-0060 Aggregate stage and the
retention point of ADR-0059.  It owns no persistence of its own: every read and
every removal is delegated to the module that already owns that contract:

- :func:`klea_eval.results.read_index` lists and locates runs through
  ``runs/index.jsonl`` (ADR-0059);
- :func:`klea_eval.results.load_stored_run` reads a run's ``run.json`` envelope
  and its ADR-0058 metrics summary;
- :func:`klea_eval.workspace.run_dir` and
  :func:`klea_eval.workspace.is_complete` locate a published run directory and
  check its zero-byte ``COMPLETE`` marker;
- :func:`klea_eval.scoring.aggregate_suite` computes the suite-level aggregate,
  so this module never re-derives a score.

Retention (ADR-0059, D11) keeps the most recent ``DEFAULT_RETENTION`` completed
runs per case.  By default an older run is archived: only its ``workspace/``
tree is removed, ``run.json``, ``metrics.jsonl``, ``COMPLETE`` and its index line
survive, and an ``ARCHIVED`` marker is written beside them so the run still
resolves while it is no longer a fresh result.  Purge mode removes the whole
directory of an older completed run as one unit instead and rewrites
``runs/index.jsonl`` atomically through a fsynced sibling so the surviving lines
keep their file order.  An incomplete run, a non-completed index line and a
leftover ``.tmp`` directory is never counted as a result and never deleted.

:func:`check_consistency` and :func:`detect_drift` are the explicit
check-and-repair pass over the same files (``klea-eval check``): a complete run
the index omits is re-indexed, a duplicate or orphan index line is dropped, and
an incomplete (``.tmp`` or unmarked) directory is only flagged, never deleted.

Deliberately deferred, all belonging to later phases of the implementation plan:

- the automatic post-publish retention hook in :mod:`klea_eval.pipeline`;
- a startup index/directory consistency check or an automatic rebuild-index
  command: :func:`check_consistency` is the explicit, operator-invoked pass
  instead;
- HITL ``interrupt`` resume, provider pricing (a cost stays derivable from the
  recorded token counts), the bounded worker pool, MLflow export and the
  Markdown reporter.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from klea_eval import locking, metrics, results, scoring, workspace
from klea_eval.metrics import RunMetrics

logger = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_RETENTION",
    "ApiError",
    "ConsistencyResult",
    "RetentionResult",
    "RunNotFoundError",
    "RunRecord",
    "apply_retention",
    "get_run",
    "list_runs",
    "suite_summary",
]

#: Number of completed runs kept per case by retention (D11, ADR-0059).
DEFAULT_RETENTION = 20


class ApiError(Exception):
    """Base error for the run read/inspect API and retention."""


class RunNotFoundError(ApiError):
    """Raised when a run is not listed, or is listed but not complete on disk."""


@dataclass(frozen=True, slots=True)
class RunRecord:
    """One stored run: its index line, its envelope and its metrics summary."""

    run_id: str
    case_id: str
    status: str
    timestamp: str
    metrics_path: str
    schema_version: str
    metadata: results.RunMetadata | None = None
    metrics: RunMetrics | None = None

    @property
    def passed(self) -> bool:
        """Whether the run's metrics report task success."""
        return self.metrics is not None and self.metrics.task_success is True

    def to_dict(self) -> dict[str, Any]:
        """Return the run record as a plain, JSON-ready mapping."""
        return {
            "run_id": self.run_id,
            "case_id": self.case_id,
            "status": self.status,
            "timestamp": self.timestamp,
            "metrics_path": self.metrics_path,
            "schema_version": self.schema_version,
            "passed": self.passed,
            "metadata": _json_form(self.metadata),
            "metrics": _json_form(self.metrics),
        }


@dataclass(frozen=True, slots=True)
class RetentionResult:
    """What a retention pass kept and pruned (ADR-0059, D11)."""

    keep: int = DEFAULT_RETENTION
    kept_runs: tuple[str, ...] = ()
    pruned_runs: tuple[str, ...] = ()
    archived_runs: tuple[str, ...] = ()
    kept_entries: int = 0
    removed_entries: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Return the retention result as a plain, JSON-ready mapping."""
        return {
            "keep": self.keep,
            "kept_runs": list(self.kept_runs),
            "pruned_runs": list(self.pruned_runs),
            "archived_runs": list(self.archived_runs),
            "kept_entries": self.kept_entries,
            "removed_entries": self.removed_entries,
        }


def get_run(run_id: str, root: str | Path | None = None) -> RunRecord:
    """Return the stored run named ``run_id``.

    The identifier is looked up through ``runs/index.jsonl`` first, so a run that
    is not listed is never read from disk.  A listed run whose directory lacks
    the ``COMPLETE`` marker is an interrupted run, not a result, and raises
    :class:`RunNotFoundError`.  The envelope and the metrics summary are read by
    :func:`klea_eval.results.load_stored_run`, which enforces the ADR-0059 schema
    version rather than reinterpreting an unknown one.
    """
    if not isinstance(run_id, str) or not run_id.strip():
        raise ApiError("run_id must be a non-empty string")

    identifier = run_id.strip()
    root_path = Path(root) if root is not None else None
    entry = _find_entry(identifier, root_path)
    directory = workspace.run_dir(identifier, root_path)
    logger.debug(f"{identifier = }, {entry.case_id = }, {directory = }")

    if not workspace.is_complete(directory):
        raise RunNotFoundError(
            f"run {identifier!r} is listed but not complete at {directory}"
        )

    try:
        stored = results.load_stored_run(directory)
    except results.ResultsSchemaError:
        raise
    except results.ResultsError as exc:
        raise ApiError(f"could not read run {identifier!r}: {exc}") from exc

    record = RunRecord(
        run_id=entry.run_id,
        case_id=entry.case_id,
        status=entry.status,
        timestamp=entry.timestamp,
        metrics_path=entry.metrics_path,
        schema_version=entry.schema_version,
        metadata=stored.metadata,
        metrics=stored.metrics,
    )
    logger.debug(f"{record.run_id = }, {record.passed = }")
    return record


def list_runs(
    root: str | Path | None = None,
    *,
    case_id: str | None = None,
    status: str | None = None,
) -> tuple[results.IndexEntry, ...]:
    """List the index entries, in file order, optionally filtered.

    Listing reads ``runs/index.jsonl`` only and never opens a run directory, so
    it answers a cheap suite query without touching per-run detail (ADR-0059).
    ``case_id`` matches exactly; ``status`` matches case-insensitively.
    """
    wanted_case = _optional_filter(case_id, "case_id")
    wanted_status = _optional_filter(status, "status", lower=True)

    entries = [
        entry
        for entry in results.read_index(root)
        if _matches(entry, wanted_case, wanted_status)
    ]
    logger.debug(f"{root = }, {wanted_case = }, {wanted_status = }, {len(entries) = }")
    return tuple(entries)


def suite_summary(
    root: str | Path | None = None,
    *,
    k: int = scoring.DEFAULT_K,
    case_ids: Sequence[str] | None = None,
) -> scoring.SuiteAggregate:
    """Return the suite-level aggregate of the stored runs (ADR-0060).

    This is a thin delegation to :func:`klea_eval.scoring.aggregate_suite`, so
    ``pass_at_k`` and ``suite_score`` keep exactly the semantics the scoring
    module owns; this module only exposes them to the API and the CLI.
    """
    logger.debug(f"{root = }, {k = }, {case_ids = }")
    return scoring.aggregate_suite(root, k=k, case_ids=case_ids)


def apply_retention(
    root: str | Path | None = None,
    *,
    keep: int = DEFAULT_RETENTION,
    purge: bool = False,
    dry_run: bool = False,
) -> RetentionResult:
    """Keep the most recent ``keep`` completed runs per case, prune the rest.

    Only completed index entries are considered; they are grouped by ``case_id``
    in first-index-occurrence order and the most recent ``keep`` of each case are
    kept (ADR-0059).  By default a run beyond the window is archived: an
    ``ARCHIVED`` marker is written and fsynced beside the surviving
    ``run.json``, ``metrics.jsonl`` and ``COMPLETE`` first, and only then is its
    ``workspace/`` tree removed, so a marker-write failure leaves both the
    workspace artifacts and the ``COMPLETE`` marker intact.  Its index line is
    kept, so the run still resolves while no longer being a fresh result; a
    failed workspace removal after the marker is only logged, because the run is
    already archived and listed.  A run that already carries ``ARCHIVED`` and no
    longer has a ``workspace/`` tree is skipped, so a second pass is a no-op; an
    archived run whose tree survived an interrupted pass has that removal
    retried.  With ``purge`` a run loses its whole directory in one removal and
    its index line is dropped by an atomic rewrite of ``runs/index.jsonl``, so a
    run directory is never edited in place; an index line whose directory an
    interrupted pass already removed is dropped by the next pass, so the index
    never keeps naming a deleted run.  ``dry_run`` reports what would be
    archived or purged without touching the filesystem.  A real pass revalidates
    each planned removal against the on-disk run record and carries it out under
    that run's per-run lock, then drops the index lines of the purged runs once
    every run lock is released.  An absent or empty index is a no-op.  A run that
    lacks the ``COMPLETE`` marker is an interrupted run,
    not a result, so it is never pruned: neither a purge nor an archive removes
    anything from it, and its index line is kept.
    """
    if isinstance(keep, bool) or not isinstance(keep, int):
        raise ApiError(f"keep must be an integer, got {type(keep).__name__}")
    if keep < 1:
        raise ApiError(f"keep must be at least 1, got {keep}")
    if not isinstance(purge, bool):
        raise ApiError(f"purge must be a boolean, got {type(purge).__name__}")
    if not isinstance(dry_run, bool):
        raise ApiError(f"dry_run must be a boolean, got {type(dry_run).__name__}")

    root_path = Path(root) if root is not None else None

    if dry_run:
        # A dry run only reports what a pass would do, so it must leave the
        # filesystem untouched: taking the index lock would create ``runs/`` and
        # ``index.jsonl.lock`` as a side effect, so the index is read without it.
        plan = _retention_plan(
            results.read_index(root_path), root_path, keep=keep, purge=purge
        )
        return _reported_retention(plan, keep=keep)

    # The index snapshot and the retention decision are one read-modify-write of
    # ``runs/index.jsonl``, so they are taken under the cross-process index lock
    # and no append can land between them.  The lock is released again before any
    # removal below: an ``rmtree`` or a marker write can be slow, and holding the
    # lock across it would block every index append for its duration.
    with locking.index_lock(results.index_path(root_path)):
        plan = _retention_plan(
            results.read_index(root_path), root_path, keep=keep, purge=purge
        )

    return _apply_retention(plan, root_path, keep=keep)


@dataclass(frozen=True, slots=True)
class _RetentionPlan:
    """The decision of one retention pass, taken while the index lock is held."""

    keep: int
    entries: tuple[results.IndexEntry, ...] = ()
    to_purge: tuple[results.IndexEntry, ...] = ()
    to_archive: tuple[results.IndexEntry, ...] = ()


def _retention_plan(
    entries: Sequence[results.IndexEntry],
    root: Path | None,
    *,
    keep: int,
    purge: bool,
) -> _RetentionPlan:
    """Decide what one retention pass removes, without changing anything.

    The decision reads the run directories to tell a purge candidate from an
    already archived run, an interrupted one and a missing directory, but it
    writes nothing: the caller takes it under the index lock and performs the
    removals after releasing it.
    """
    entry_tuple = tuple(entries)
    if not entry_tuple:
        logger.debug(f"{root = }, {keep = }, {purge = }, no index entries")
        return _RetentionPlan(keep=keep)

    dropped = _prune_positions(entry_tuple, keep)
    if not dropped:
        logger.debug(f"{root = }, {keep = }, {purge = }, nothing to prune")
        return _RetentionPlan(keep=keep, entries=entry_tuple)

    to_purge: list[results.IndexEntry] = []
    to_archive: list[results.IndexEntry] = []
    for position in sorted(dropped):
        entry = entry_tuple[position]
        directory = workspace.run_dir(entry.run_id, root)

        if directory.is_dir() and not workspace.is_complete(directory):
            logger.warning(
                "api: run %s is incomplete (no COMPLETE marker); not pruning it",
                entry.run_id,
            )
            continue

        if purge:
            # A missing directory is still a purge candidate: an earlier pass
            # removed it but was interrupted before it dropped the index line, so
            # the line is dropped now and the index stops naming a deleted run
            # instead of reporting it as an orphan on the next drift check
            # (ADR-0059).
            if directory.is_dir():
                logger.debug(
                    f"api: run {entry.run_id} is a purge candidate at {directory}"
                )
            else:
                logger.debug(
                    f"api: run {entry.run_id} is a completed purge at {directory}"
                )
            to_purge.append(entry)
            continue

        if workspace.is_archived(directory):
            # An earlier archive pass wrote ``ARCHIVED`` and was then interrupted
            # before it removed the workspace tree, so the leftover tree is
            # retried here instead of the run being skipped as already archived.
            if (directory / workspace.WORKSPACE_DIR_NAME).is_dir():
                logger.debug(
                    f"api: run {entry.run_id} is archived with a leftover "
                    f"workspace at {directory}"
                )
                to_archive.append(entry)
                continue
            logger.debug(f"api: run {entry.run_id} is already archived at {directory}")
            continue
        if not directory.is_dir():
            logger.debug(f"api: run {entry.run_id} has no directory at {directory}")
            continue
        logger.debug(f"api: run {entry.run_id} is an archive candidate at {directory}")
        to_archive.append(entry)

    logger.debug(
        f"{len(entry_tuple) = }, {len(dropped) = }, "
        f"{len(to_purge) = }, {len(to_archive) = }"
    )
    return _RetentionPlan(
        keep=keep,
        entries=entry_tuple,
        to_purge=tuple(to_purge),
        to_archive=tuple(to_archive),
    )


def _reported_retention(plan: _RetentionPlan, *, keep: int) -> RetentionResult:
    """Render ``plan`` as the result of a dry run, which changes nothing."""
    pruned = tuple(entry.run_id for entry in plan.to_purge)
    result = RetentionResult(
        keep=keep,
        kept_runs=tuple(entry.run_id for entry in plan.entries),
        pruned_runs=pruned,
        archived_runs=tuple(entry.run_id for entry in plan.to_archive),
        kept_entries=len(plan.entries),
        removed_entries=len(pruned),
    )
    logger.debug(
        f"{result.kept_entries = }, {result.removed_entries = }, "
        f"{len(result.pruned_runs) = }, {len(result.archived_runs) = }"
    )
    return result


def _matches_plan(entry: results.IndexEntry, run_dir: Path) -> bool:
    """Return whether ``run_dir`` still matches the planned ``entry``.

    The plan is computed under the index lock but carried out later, so the
    run directory may have been rewritten or replaced in between.  Re-read the
    on-disk record under the per-run lock and refuse a stale plan entry.
    """
    try:
        metadata = results.read_metadata(run_dir)
    except (results.ResultsError, OSError):
        return False
    return (
        metadata.run_id == entry.run_id
        and metadata.case_id == entry.case_id
        and metadata.status == entry.status
    )


def _apply_retention(
    plan: _RetentionPlan,
    root: Path | None,
    *,
    keep: int,
) -> RetentionResult:
    """Carry out ``plan`` under each run's per-run lock, with no index lock held.

    The marker writes, the workspace removals and their fsyncs run here, so a
    slow removal never blocks an index append and the index lock is only taken
    after every run lock is released.  A purge rewrites the index only after its
    directories are gone, and that rewrite re-reads the index under the lock, so
    a line appended in the meantime survives and only the runs whose directory
    was actually removed lose their lines.
    """
    pruned: list[str] = []
    purged: set[str] = set()
    archived: list[str] = []

    for entry in plan.to_purge:
        directory = workspace.run_dir(entry.run_id, root)
        with locking.run_lock(directory):
            if not _matches_plan(entry, directory):
                logger.debug(f"skipping stale purge plan entry {entry.run_id = }")
                continue
            if directory.is_dir():
                try:
                    shutil.rmtree(directory)
                except OSError as exc:
                    logger.warning(
                        "api: could not purge the run directory %s (%s)",
                        directory,
                        exc,
                    )
                    continue
                logger.debug(f"api: purged run {entry.run_id} at {directory}")
            else:
                # The directory is already gone: an earlier pass removed it and was
                # interrupted before it dropped the index line, so only the line is
                # dropped here.  The run counts as pruned either way, which keeps
                # ``pruned_runs`` and ``removed_entries`` derived from one set.
                logger.debug(
                    f"api: run {entry.run_id} has no directory at {directory}; "
                    "completing its purge"
                )
            pruned.append(entry.run_id)
            purged.add(entry.run_id)

    for entry in plan.to_archive:
        directory = workspace.run_dir(entry.run_id, root)
        with locking.run_lock(directory):
            if not _matches_plan(entry, directory):
                logger.debug(f"skipping stale archive plan entry {entry.run_id = }")
                continue
            workspace_dir = directory / workspace.WORKSPACE_DIR_NAME
            try:
                _write_marker(directory, workspace.ARCHIVED_MARKER_NAME)
            except OSError as exc:
                logger.warning("api: could not archive run %s (%s)", entry.run_id, exc)
                continue

            if workspace_dir.is_dir():
                try:
                    shutil.rmtree(workspace_dir)
                except OSError as exc:
                    logger.warning(
                        "api: could not remove the workspace of archived run %s (%s)",
                        entry.run_id,
                        exc,
                    )

            archived.append(entry.run_id)
            logger.debug(f"api: archived run {entry.run_id} at {directory}")

    if purged:
        _drop_index_lines(root, purged)

    kept_runs = tuple(
        entry.run_id for entry in plan.entries if entry.run_id not in purged
    )
    # Both reported values come from the one removal sequence, so a run that was
    # pruned but whose directory was already gone is counted exactly once.
    removed = tuple(pruned)
    result = RetentionResult(
        keep=keep,
        kept_runs=kept_runs,
        pruned_runs=removed,
        archived_runs=tuple(archived),
        kept_entries=len(kept_runs),
        removed_entries=len(removed),
    )
    logger.debug(
        f"{result.kept_entries = }, {result.removed_entries = }, "
        f"{len(result.pruned_runs) = }, {len(result.archived_runs) = }"
    )
    return result


def _drop_index_lines(root: str | Path | None, run_ids: set[str]) -> None:
    """Drop every index line naming a run in ``run_ids`` under one lock hold.

    The index is re-read inside the lock, so a line appended by a concurrent
    writer between the retention decision and this rewrite is preserved unless it
    names a purged run.  ``_write_index`` is called lock-free because the lock is
    already held here and ``index_lock`` is not re-entrant.
    """
    target = results.index_path(root)
    with locking.index_lock(target):
        entries = results.read_index(root)
        survivors = [entry for entry in entries if entry.run_id not in run_ids]
        _write_index(target, survivors)

    logger.debug(f"{target = }, {len(run_ids) = }, {len(survivors) = }")


#: Suffix of the transient backup directory created while a run is replaced.
_SUPERSEDED_SUFFIX = ".superseded"


@dataclass(frozen=True, slots=True)
class ConsistencyResult:
    """The drift :func:`detect_drift` found, and what a repair applied."""

    repaired: bool = False
    missing_entries: tuple[str, ...] = ()
    orphan_entries: tuple[str, ...] = ()
    duplicate_entries: tuple[str, ...] = ()
    unmarked_directories: tuple[str, ...] = ()
    staging_directories: tuple[str, ...] = ()
    archived_directories: tuple[str, ...] = ()
    unrepairable_entries: tuple[str, ...] = ()

    @property
    def has_drift(self) -> bool:
        """Whether the index disagrees with the run directories."""
        return bool(
            self.missing_entries
            or self.orphan_entries
            or self.duplicate_entries
            or self.unmarked_directories
        )

    @property
    def unrepairable(self) -> bool:
        """Whether drift remains that a repair cannot fix."""
        return bool(self.unmarked_directories or self.unrepairable_entries)

    def to_dict(self) -> dict[str, Any]:
        """Return the result as a plain, JSON-ready mapping."""
        return {
            "repaired": self.repaired,
            "missing_entries": list(self.missing_entries),
            "orphan_entries": list(self.orphan_entries),
            "duplicate_entries": list(self.duplicate_entries),
            "unmarked_directories": list(self.unmarked_directories),
            "staging_directories": list(self.staging_directories),
            "archived_directories": list(self.archived_directories),
            "unrepairable_entries": list(self.unrepairable_entries),
        }


def detect_drift(root: str | Path | None = None) -> ConsistencyResult:
    """Detect drift between ``runs/index.jsonl`` and the run directories.

    The pass is read-only: it never edits the index or a run directory.  It
    reuses :func:`klea_eval.results.read_index` for the index and
    :func:`klea_eval.workspace.is_complete` for a directory, so no second index
    format is introduced.  The reported classes are:

    - a complete run directory that the index does not name;
    - an index line whose run directory is absent (an orphan);
    - a ``run_id`` named by more than one index line (a duplicate);
    - a final run directory without the ``COMPLETE`` marker (unmarked).

    A ``COMPLETE`` run that also carries ``ARCHIVED`` is reported separately as
    informational: an archived directory with an index line is neither missing,
    orphan nor unmarked, so it is excluded from :attr:`has_drift` and
    :attr:`unrepairable`.  An archived directory with no index line is still an
    ordinary missing entry, repairable from its retained ``run.json``; an
    ``ARCHIVED`` marker without ``COMPLETE`` stays unmarked and unrepairable.

    A leftover ``<run_id>.tmp`` staging directory is counted separately and is
    never drift: an interrupted run is never a result and never carries an index
    line.  The transient ``<index>.tmp`` sibling of an interrupted index rewrite
    is ignored for the same reason.
    """
    root_path = Path(root) if root is not None else None
    entries = results.read_index(root_path)

    complete_dirs: list[str] = []
    unmarked: list[str] = []
    archived: list[str] = []
    staging: list[str] = []
    runs_directory = workspace.runs_dir(root_path)
    index_sibling = _index_temp_name(results.index_path(root_path))
    if runs_directory.is_dir():
        for item in sorted(runs_directory.iterdir(), key=lambda path: path.name):
            if item.name == index_sibling:
                # The transient sibling a ``_write_index`` rewrite writes before
                # it renames it into place is never a run directory and never
                # drift (ADR-0059).
                logger.debug(f"api: ignoring the transient index sibling {item}")
                continue
            if not item.is_dir():
                continue
            name = item.name
            if name.endswith(workspace.TMP_SUFFIX):
                staging.append(name[: -len(workspace.TMP_SUFFIX)])
                logger.debug(f"api: ignoring incomplete staging directory {item}")
                continue
            if name.endswith(_SUPERSEDED_SUFFIX):
                logger.debug(f"api: ignoring superseded backup {item}")
                continue
            if not workspace.is_complete(item):
                unmarked.append(name)
                logger.warning("api: run directory %s has no COMPLETE marker", item)
                continue
            if workspace.is_archived(item):
                archived.append(name)
                logger.debug(f"api: run directory {item} is archived")
                continue
            complete_dirs.append(name)

    indexed: dict[str, int] = {}
    duplicates: list[str] = []
    for entry in entries:
        if entry.run_id in indexed:
            indexed[entry.run_id] += 1
            if entry.run_id not in duplicates:
                duplicates.append(entry.run_id)
            continue
        indexed[entry.run_id] = 1

    complete_ids = set(complete_dirs)
    unmarked_ids = set(unmarked)
    archived_ids = set(archived)
    missing: list[str] = []
    for run_id in complete_dirs:
        if run_id not in indexed:
            missing.append(run_id)
            logger.warning("api: complete run %s is missing from the index", run_id)
    for run_id in archived:
        if run_id not in indexed:
            missing.append(run_id)
            logger.warning("api: archived run %s is missing from the index", run_id)

    orphans: list[str] = []
    for run_id in indexed:
        if run_id in complete_ids or run_id in unmarked_ids or run_id in archived_ids:
            continue
        orphans.append(run_id)
        logger.warning("api: index line for run %s has no run directory", run_id)

    for run_id in duplicates:
        logger.warning("api: run %s has duplicate index lines", run_id)

    result = ConsistencyResult(
        missing_entries=tuple(missing),
        orphan_entries=tuple(orphans),
        duplicate_entries=tuple(duplicates),
        unmarked_directories=tuple(unmarked),
        staging_directories=tuple(staging),
        archived_directories=tuple(archived),
    )
    logger.debug(f"{len(entries) = }, {result.has_drift = }, {len(staging) = }")
    return result


def check_consistency(
    root: str | Path | None = None,
    *,
    repair: bool = False,
) -> ConsistencyResult:
    """Check the run index, optionally repairing the drift it finds.

    Without ``repair`` this is exactly :func:`detect_drift`, so a caller can
    inspect the drift first.  With ``repair`` each class is fixed in order:

    1. a complete, unindexed run is re-indexed through
       :func:`klea_eval.results.append_index_entry`; a run whose ``run.json``
       cannot be read is reported as unrepairable and left untouched;
    2. duplicate and orphan index lines are dropped by one atomic rewrite of
       ``runs/index.jsonl``, keeping the first line of a duplicated ``run_id``.

    An unmarked final directory and a leftover ``.tmp`` directory are only
    flagged: neither is ever deleted and neither gets an index line.  The repair
    is idempotent, so a second pass finds no repairable drift.
    """
    root_path = Path(root) if root is not None else None
    detected = detect_drift(root_path)
    if not repair or not detected.has_drift:
        logger.debug(f"{root_path = }, {repair = }, nothing to repair")
        return detected

    unrepairable: list[str] = []
    for run_id in detected.missing_entries:
        directory = workspace.run_dir(run_id, root_path)
        try:
            metadata = results.read_metadata(directory)
            results.append_index_entry(results.to_index_entry(metadata), root_path)
        except (results.ResultsError, OSError) as exc:
            logger.warning("api: could not re-index run %s: %s", run_id, exc)
            unrepairable.append(run_id)
            continue
        logger.info("api: re-indexed run %s", run_id)

    if detected.orphan_entries or detected.duplicate_entries:
        # The index is re-read, repaired and rewritten under a single lock hold:
        # a concurrent ``append_index_entry`` (which appends under the same lock)
        # either commits before the read, so its line survives, or after the
        # write, so it is never dropped.  The previous read-then-rewrite sequence
        # lost any line appended between the two.
        _repair_index(
            root_path,
            set(detected.orphan_entries),
            set(detected.duplicate_entries),
        )
        for run_id in detected.orphan_entries:
            logger.warning("api: dropped orphan index line for run %s", run_id)
        for run_id in detected.duplicate_entries:
            logger.warning("api: dropped duplicate index lines for run %s", run_id)

    return ConsistencyResult(
        repaired=True,
        missing_entries=detected.missing_entries,
        orphan_entries=detected.orphan_entries,
        duplicate_entries=detected.duplicate_entries,
        unmarked_directories=detected.unmarked_directories,
        staging_directories=detected.staging_directories,
        archived_directories=detected.archived_directories,
        unrepairable_entries=tuple(unrepairable),
    )


def _repair_index(
    root: Path | None,
    orphans: set[str],
    duplicates: set[str],
) -> None:
    """Drop orphan and duplicate index lines under one lock hold.

    The index is read, repaired and rewritten while
    :func:`klea_eval.locking.index_lock` is held, so an append committed by a
    concurrent writer between the read and the write can no longer be dropped.
    The write goes through the lock-free :func:`_write_index` because the lock is
    already held here and ``index_lock`` is not re-entrant.
    """
    target = results.index_path(root)
    with locking.index_lock(target):
        entries = results.read_index(root)
        survivors = _surviving_entries(entries, orphans, duplicates)
        _write_index(target, survivors)

    logger.debug(f"{target = }, {len(survivors) = }")


def _surviving_entries(
    entries: Sequence[results.IndexEntry],
    orphans: set[str],
    duplicates: set[str],
) -> list[results.IndexEntry]:
    """Return the index lines left after dropping orphans and duplicates."""
    seen: set[str] = set()
    survivors: list[results.IndexEntry] = []
    for entry in entries:
        if entry.run_id in orphans:
            continue
        if entry.run_id in duplicates and entry.run_id in seen:
            continue
        seen.add(entry.run_id)
        survivors.append(entry)

    logger.debug(f"{len(entries) = }, {len(survivors) = }")
    return survivors


def _find_entry(run_id: str, root: str | Path | None) -> results.IndexEntry:
    """Return the index entry of ``run_id``, or raise :class:`RunNotFoundError`."""
    for entry in results.read_index(root):
        if entry.run_id == run_id:
            logger.debug(f"{run_id = }, {entry.case_id = }")
            return entry

    raise RunNotFoundError(
        f"run {run_id!r} is not listed in {results.index_path(root)}"
    )


def _matches(
    entry: results.IndexEntry,
    case_id: str | None,
    status: str | None,
) -> bool:
    """Whether ``entry`` satisfies the optional case and status filters."""
    if case_id is not None and entry.case_id != case_id:
        return False
    return status is None or entry.status.strip().lower() == status


def _optional_filter(value: Any, label: str, *, lower: bool = False) -> str | None:
    """Normalise an optional string filter, rejecting a non-string value."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ApiError(f"{label} must be a string or None, got {type(value).__name__}")

    text = value.strip()
    if not text:
        return None
    return text.lower() if lower else text


def _is_completed(entry: results.IndexEntry) -> bool:
    """Whether the index line names a completed run."""
    return entry.status.strip().lower() == metrics.STATUS_COMPLETED


def _prune_positions(
    entries: Sequence[results.IndexEntry], keep: int
) -> frozenset[int]:
    """Return the index positions of the completed runs retention would prune.

    The keep window counts distinct run identifiers per case, not index lines:
    ordering the runs by their latest occurrence and dropping every line of a
    run outside the window means a legacy index that lists one run twice cannot
    keep an old run alive, and every dropped run's directory and index lines
    stay consistent.
    """
    per_case: dict[str, dict[str, list[int]]] = {}
    for position, entry in enumerate(entries):
        if _is_completed(entry):
            per_case.setdefault(entry.case_id, {}).setdefault(entry.run_id, []).append(
                position
            )

    dropped: set[int] = set()
    for runs in per_case.values():
        ordered = sorted(runs.values(), key=lambda positions: positions[-1])
        for positions in ordered[:-keep]:
            dropped.update(positions)

    logger.debug(f"{len(entries) = }, {len(per_case) = }, {len(dropped) = }")
    return frozenset(dropped)


def _index_temp_name(target: Path) -> str:
    """Return the name of the transient sibling a ``_write_index`` rewrite uses.

    The sibling is written, fsynced and renamed into place while the index lock
    is held, so one fixed name is enough; :func:`detect_drift` ignores that name
    so a crash between the write and the rename is never reported as drift.
    """
    return f"{Path(target).name}.tmp"


def _rewrite_index(target: Path, entries: Sequence[results.IndexEntry]) -> None:
    """Rewrite ``runs/index.jsonl`` atomically from ``entries``, in order.

    The whole sequence runs under the cross-process lock of
    :mod:`klea_eval.locking`, derived from ``target`` itself, so a retention
    rewrite and an index append contend on the same ``<index>.lock`` and two
    processes cannot duplicate a run id or lose an entry.
    """
    with locking.index_lock(target):
        _write_index(target, entries)


def _write_index(target: Path, entries: Sequence[results.IndexEntry]) -> None:
    """Write ``entries`` to ``target`` atomically; the caller holds the lock.

    The surviving lines are written to a fsynced sibling temporary file that is
    moved into place with :func:`os.replace`, so a reader sees the old index or
    the new one and never a truncated file.  The index is never edited in place.
    """
    lines = [
        json.dumps(entry.to_dict(), sort_keys=True, ensure_ascii=True)
        for entry in entries
    ]
    payload = "".join(f"{line}\n" for line in lines).encode()
    temporary = target.with_name(_index_temp_name(target))

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, target)
        # Workspace owns the directory-fsync semantics; reuse them here so the
        # rename is as durable as it is for a published run.
        workspace._fsync_dir(target.parent)
    except OSError as exc:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            logger.debug(f"{temporary = }")
        raise ApiError(f"could not rewrite '{target}': {exc}") from exc

    logger.debug(f"{target = }, {len(entries) = }, {len(payload) = }")


def _write_marker(directory: Path, marker_name: str) -> None:
    """Write a zero-byte ``marker_name`` in ``directory`` and fsync it.

    The marker is flushed and its directory entry fsynced through
    :func:`klea_eval.workspace._fsync_dir`, so an archived run is as durable as a
    published one.
    """
    marker_path = Path(directory) / marker_name
    descriptor = os.open(marker_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    workspace._fsync_dir(Path(directory))
    logger.debug(f"{marker_path = }")


def _json_form(value: Any) -> Any:
    """Return the JSON-ready form of a record that exposes ``to_dict``."""
    if value is None:
        return None

    renderer = getattr(value, "to_dict", None)
    if callable(renderer):
        return renderer()
    return value
