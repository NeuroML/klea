# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Offline tests for the run read/inspect API and retention (P8).

The tests build a throwaway evaluation workspace under ``tmp_path`` and write
synthetic runs into it with the ADR-0059 writer and the run manager's metric
appender, so no network, server or model is involved: a "run" is a prepared
directory, one or more turn records in ``metrics.jsonl``, a ``run.json``
envelope, the ``COMPLETE`` marker and one ``runs/index.jsonl`` line.

Covered here: reading a stored run through :func:`klea_eval.api.get_run`, the
unknown, missing and incomplete run faults, the index-order listing and its
filters, the suite aggregate delegation, the ADR-0059 retention policy (last
:data:`klea_eval.api.DEFAULT_RETENTION` completed runs per case) and the CLI
commands that expose them.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from klea_eval import api, results, run_manager, workspace
from klea_eval.ui.cli import app
from typer.testing import CliRunner

pytestmark = pytest.mark.eval

#: Index status of a completed run, as the run manager records it.
COMPLETED = run_manager.STATUS_COMPLETED

#: Index status of a failed run, as the run manager records it.
FAILED = run_manager.STATUS_FAILED

#: Fixed timestamp for the synthetic index lines, so listing order is stable.
TIMESTAMP = "2026-01-01T00:00:00+00:00"


def _turn_record(
    run_id: str,
    case_id: str,
    *,
    passed: bool | None,
    expects_grade: bool = True,
    turn_number: int = 1,
) -> dict[str, object]:
    """Build one ``metrics.jsonl`` turn record in the run manager's shape."""
    outcome = (
        None
        if passed is None
        else {
            "task_success": passed,
            "passed": passed,
            "score": 1.0 if passed else 0.0,
        }
    )
    return {
        "case_id": case_id,
        "run_id": run_id,
        "user_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}:user")),
        "chat_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{run_id}:chat")),
        "turn_number": turn_number,
        "role": "user",
        "status": COMPLETED,
        "attempts": 1,
        "task_success": passed,
        "expects_grade": expects_grade,
        "score": outcome,
    }


def _make_run(
    root: Path,
    run_id: str,
    case_id: str,
    *,
    passed: bool | None = True,
    expects_grade: bool = True,
    status: str = COMPLETED,
    write_metrics: bool = True,
) -> Path:
    """Write and publish one synthetic run, then append its index line."""
    staging = workspace.prepare_run(run_id, root)
    if write_metrics:
        run_manager.append_metric(
            workspace.metrics_path(staging),
            _turn_record(run_id, case_id, passed=passed, expects_grade=expects_grade),
        )

    metadata = results.RunMetadata(
        run_id=run_id,
        case_id=case_id,
        status=status,
        harness_seed="0",
        case_version="1.0",
        expects_grade=expects_grade,
    )
    stamped = results.write_metadata(staging, metadata)
    published = workspace.publish_run(run_id, root)
    results.append_index_entry(results.to_index_entry(stamped), root)
    return published


def _make_unindexed_run(
    root: Path,
    run_id: str,
    case_id: str,
    *,
    passed: bool | None = True,
    expects_grade: bool = True,
    status: str = COMPLETED,
    complete: bool = False,
    archived: bool = False,
) -> Path:
    """Write ``run.json`` and ``metrics.jsonl`` but no index line.

    The run directory is created directly rather than published, so it carries
    neither an index entry nor (unless requested) the ``COMPLETE`` or
    ``ARCHIVED`` markers that the report uses to classify it.
    """
    run_path = workspace.run_dir(run_id, root)
    run_path.mkdir(parents=True, exist_ok=True)
    run_manager.append_metric(
        workspace.metrics_path(run_path),
        _turn_record(run_id, case_id, passed=passed, expects_grade=expects_grade),
    )

    metadata = results.RunMetadata(
        run_id=run_id,
        case_id=case_id,
        status=status,
        harness_seed="0",
        case_version="1.0",
        expects_grade=expects_grade,
    )
    results.write_metadata(run_path, metadata)
    if complete:
        (run_path / workspace.COMPLETE_MARKER_NAME).write_text("", encoding="utf-8")
    if archived:
        (run_path / workspace.ARCHIVED_MARKER_NAME).write_text("", encoding="utf-8")
    return run_path


def _append_entry(
    root: Path,
    run_id: str,
    case_id: str,
    *,
    status: str = COMPLETED,
) -> results.IndexEntry:
    """Append one index line without creating a run directory."""
    entry = results.IndexEntry(
        run_id=run_id,
        case_id=case_id,
        status=status,
        timestamp=TIMESTAMP,
    )
    results.append_index_entry(entry, root)
    return entry


def _index_ids(root: Path) -> list[str]:
    """Return the ``run_id`` of every index line, in file order."""
    return [entry.run_id for entry in results.read_index(root)]


def _index_lines(root: Path) -> list[dict[str, object]]:
    """Parse ``runs/index.jsonl`` line by line."""
    target = results.index_path(root)
    return [
        json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()
    ]


def _populate_case(root: Path, case_id: str, count: int, prefix: str) -> list[str]:
    """Create ``count`` completed runs for one case, oldest first."""
    run_ids: list[str] = []
    for index in range(count):
        run_id = f"{prefix}-{index:02d}"
        _make_run(root, run_id, case_id, passed=index % 2 == 0)
        run_ids.append(run_id)
    return run_ids


def test_run_not_found_is_an_api_error() -> None:
    assert issubclass(api.RunNotFoundError, api.ApiError)
    assert issubclass(api.ApiError, Exception)


def test_get_run_returns_envelope_and_metrics(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a", passed=True)

    record = api.get_run("run-1", root)

    assert record.run_id == "run-1"
    assert record.case_id == "case-a"
    assert record.status == COMPLETED
    assert record.metrics_path == results.INDEX_METRICS_PATH
    assert record.metadata is not None
    assert record.metadata.run_id == "run-1"
    assert record.metrics is not None
    assert record.passed is True

    payload = record.to_dict()
    assert payload["run_id"] == "run-1"
    assert payload["case_id"] == "case-a"
    assert payload["passed"] is True
    assert payload["metadata"] is not None


def test_get_run_unknown_identifier_raises(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")

    with pytest.raises(api.RunNotFoundError):
        api.get_run("nope", root)


def test_get_run_rejects_an_empty_identifier(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")

    with pytest.raises(api.ApiError):
        api.get_run("", root)
    with pytest.raises(api.ApiError):
        api.get_run("   ", root)


def test_get_run_missing_directory_raises(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _append_entry(root, "run-gone", "case-a", status=COMPLETED)

    with pytest.raises(api.RunNotFoundError):
        api.get_run("run-gone", root)


def test_get_run_incomplete_directory_raises(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    directory = workspace.run_dir("run-open", root)
    directory.mkdir(parents=True)
    _append_entry(root, "run-open", "case-a", status=COMPLETED)

    with pytest.raises(api.RunNotFoundError):
        api.get_run("run-open", root)


def test_get_run_rejects_an_unknown_schema_version(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    staging = workspace.prepare_run("run-future", root)
    (staging / results.RUN_FILE_NAME).write_text(
        json.dumps(
            {
                "run_id": "run-future",
                "case_id": "case-a",
                "status": COMPLETED,
                "schema_version": "9.9",
            }
        ),
        encoding="utf-8",
    )
    workspace.publish_run("run-future", root)
    _append_entry(root, "run-future", "case-a", status=COMPLETED)

    with pytest.raises(results.ResultsSchemaError):
        api.get_run("run-future", root)


def test_run_record_passed_follows_task_success(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-pass", "case-a", passed=True)
    _make_run(root, "run-fail", "case-a", passed=False)

    assert api.get_run("run-pass", root).passed is True
    assert api.get_run("run-fail", root).passed is False

    assert api.get_run("run-fail", root).to_dict()["passed"] is False


def test_list_runs_keeps_index_order_and_filters(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-a1", "case-a", passed=True)
    _make_run(root, "run-a2", "case-a", passed=False)
    _make_run(root, "run-b1", "case-b", passed=True)
    _append_entry(root, "run-fail", "case-a", status=FAILED)

    everything = api.list_runs(root)
    assert [entry.run_id for entry in everything] == [
        "run-a1",
        "run-a2",
        "run-b1",
        "run-fail",
    ]

    case_a = api.list_runs(root, case_id="case-a")
    assert [entry.run_id for entry in case_a] == ["run-a1", "run-a2", "run-fail"]

    completed = api.list_runs(root, status="completed")
    assert [entry.run_id for entry in completed] == ["run-a1", "run-a2", "run-b1"]

    failed = api.list_runs(root, status="FAILED")
    assert [entry.run_id for entry in failed] == ["run-fail"]

    combined = api.list_runs(root, case_id="case-b", status="completed")
    assert [entry.run_id for entry in combined] == ["run-b1"]


def test_list_runs_without_an_index_is_empty(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    assert api.list_runs(root) == ()


def test_list_runs_rejects_a_non_string_filter(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")

    with pytest.raises(api.ApiError):
        api.list_runs(root, case_id=1)  # ty: ignore[invalid-argument-type]


def test_suite_summary_delegates_to_scoring(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-pass", "case-a", passed=True)
    _make_run(root, "run-fail", "case-b", passed=False)

    aggregate = api.suite_summary(root, k=1)

    assert aggregate.case_count == 2
    assert aggregate.pass_count == 1
    assert aggregate.pass_at_k == 0.5
    assert aggregate.suite_score == 0.5
    assert aggregate.to_dict()["k"] == 1


def test_apply_retention_purge_skips_an_incomplete_run(tmp_path: Path) -> None:
    """Purge drops only the completed runs outside the retention window."""
    root = tmp_path / "workspace"
    for run_id in ("run-00", "run-01", "run-02"):
        _make_run(root, run_id, "case-a", passed=True)
    (workspace.run_dir("run-01", root) / workspace.COMPLETE_MARKER_NAME).unlink()

    result = api.apply_retention(root, keep=1, purge=True)

    assert result.pruned_runs == ("run-00",)
    assert result.archived_runs == ()
    assert result.kept_entries == 2
    assert result.removed_entries == 1
    assert not workspace.run_dir("run-00", root).exists()
    assert workspace.run_dir("run-01", root).is_dir()
    assert not workspace.is_complete(workspace.run_dir("run-01", root))
    assert workspace.is_complete(workspace.run_dir("run-02", root))
    assert _index_ids(root) == ["run-01", "run-02"]


def test_apply_retention_keeps_the_last_20_per_case(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    run_ids = _populate_case(root, "case-a", 22, "run")

    result = api.apply_retention(root, keep=20)

    assert result.keep == 20
    assert result.archived_runs == tuple(run_ids[:2])
    assert result.pruned_runs == ()
    assert result.kept_entries == 22
    assert result.removed_entries == 0
    assert result.kept_runs == tuple(run_ids)

    for run_id in run_ids[:2]:
        directory = workspace.run_dir(run_id, root)
        assert directory.is_dir()
        assert workspace.is_complete(directory)
        assert workspace.is_archived(directory)
        assert not (directory / workspace.WORKSPACE_DIR_NAME).exists()

    for run_id in run_ids[2:]:
        directory = workspace.run_dir(run_id, root)
        assert directory.is_dir()
        assert not workspace.is_archived(directory)

    assert _index_ids(root) == run_ids
    assert len(_index_lines(root)) == 22

    temporary = results.index_path(root).with_name("index.jsonl.tmp")
    assert not temporary.exists()

    # purge mode still deletes the run instead of archiving it
    purge_root = tmp_path / "purge"
    purge_ids = _populate_case(purge_root, "case-a", 22, "run")

    purged = api.apply_retention(purge_root, keep=20, purge=True)

    assert purged.pruned_runs == tuple(purge_ids[:2])
    assert purged.archived_runs == ()
    assert not workspace.run_dir(purge_ids[0], purge_root).exists()
    assert not workspace.run_dir(purge_ids[1], purge_root).exists()
    assert _index_ids(purge_root) == purge_ids[2:]


def test_apply_retention_defaults_to_20(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    run_ids = _populate_case(root, "case-a", 23, "run")

    result = api.apply_retention(root)

    assert api.DEFAULT_RETENTION == 20
    assert result.keep == 20
    assert result.archived_runs == tuple(run_ids[:3])
    assert result.pruned_runs == ()
    assert result.kept_entries == 23
    assert result.removed_entries == 0
    assert _index_ids(root) == run_ids


def test_apply_retention_is_per_case(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    case_a = _populate_case(root, "case-a", 22, "a")
    case_b = _populate_case(root, "case-b", 3, "b")

    result = api.apply_retention(root, keep=20)

    assert result.archived_runs == tuple(case_a[:2])
    assert result.pruned_runs == ()
    assert result.removed_entries == 0
    assert _index_ids(root) == case_a + case_b

    for run_id in case_b:
        directory = workspace.run_dir(run_id, root)
        assert directory.is_dir()
        assert not workspace.is_archived(directory)


def test_apply_retention_within_the_window_is_a_noop(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    run_ids = _populate_case(root, "case-a", 3, "run")

    result = api.apply_retention(root, keep=20)

    assert result.removed_entries == 0
    assert result.kept_entries == 3
    assert result.pruned_runs == ()
    assert result.kept_runs == tuple(run_ids)
    assert _index_ids(root) == run_ids


def test_apply_retention_ignores_incomplete_runs_and_tmp(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    run_ids = _populate_case(root, "case-a", 2, "run")
    _append_entry(root, "run-failed", "case-a", status=FAILED)
    leftover = workspace.run_dir_tmp("run-failed", root)
    leftover.mkdir(parents=True)

    result = api.apply_retention(root, keep=1)

    assert result.archived_runs == (run_ids[0],)
    assert result.pruned_runs == ()
    assert result.removed_entries == 0
    archived = workspace.run_dir(run_ids[0], root)
    assert archived.is_dir()
    assert workspace.is_archived(archived)
    surviving = workspace.run_dir(run_ids[1], root)
    assert surviving.is_dir()
    assert not workspace.is_archived(surviving)
    assert leftover.is_dir()
    assert _index_ids(root) == run_ids + ["run-failed"]


def test_apply_retention_skips_a_stale_plan_entry(tmp_path: Path) -> None:
    """A plan entry whose run record changed is neither purged nor archived."""
    root = tmp_path / "root"
    _populate_case(root, "case-a", 3, "run")
    plan = api._retention_plan(results.read_index(root), root, keep=1, purge=False)
    assert plan.to_purge or plan.to_archive
    stale = (plan.to_purge or plan.to_archive)[0]
    stale_dir = workspace.run_dir(stale.run_id, root)
    results.run_metadata_path(stale_dir).write_text("{", encoding="utf-8")

    result = api._apply_retention(plan, root, keep=1)

    assert stale_dir.is_dir()
    assert stale.run_id in _index_ids(root)
    assert stale.run_id not in result.pruned_runs
    assert stale.run_id not in result.archived_runs


def test_apply_retention_without_an_index_is_a_noop(tmp_path: Path) -> None:
    root = tmp_path / "empty"

    result = api.apply_retention(root, keep=5)

    assert result.keep == 5
    assert result.kept_runs == ()
    assert result.pruned_runs == ()
    assert result.kept_entries == 0
    assert result.removed_entries == 0


def test_apply_retention_rejects_a_bad_keep(tmp_path: Path) -> None:
    root = tmp_path / "workspace"

    with pytest.raises(api.ApiError):
        api.apply_retention(root, keep=0)
    with pytest.raises(api.ApiError):
        api.apply_retention(root, keep=-1)
    with pytest.raises(api.ApiError):
        api.apply_retention(root, keep=True)


def test_retention_result_to_dict(tmp_path: Path) -> None:
    result = api.RetentionResult(
        keep=1,
        kept_runs=("run-b",),
        pruned_runs=("run-a",),
        archived_runs=("run-arch",),
        kept_entries=1,
        removed_entries=1,
    )

    assert result.to_dict() == {
        "keep": 1,
        "kept_runs": ["run-b"],
        "pruned_runs": ["run-a"],
        "archived_runs": ["run-arch"],
        "kept_entries": 1,
        "removed_entries": 1,
    }


# -- traversal run ids never leave the workspace root ----------------------


@pytest.mark.parametrize("run_id", ["../outside", "/abs/path", "a/b", "..\\x", ""])
def test_run_paths_reject_a_traversal_run_id(tmp_path: Path, run_id: str) -> None:
    """Neither run directory builder follows an escaping run id."""
    root = tmp_path / "workspace"

    with pytest.raises(workspace.WorkspaceError):
        workspace.run_dir(run_id, root)

    with pytest.raises(workspace.WorkspaceError):
        workspace.run_dir_tmp(run_id, root)


def test_get_run_rejects_a_traversal_run_id(tmp_path: Path) -> None:
    """The read API reports an API error instead of an escaped path."""
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")

    with pytest.raises(api.ApiError):
        api.get_run("../outside", root)


@pytest.mark.parametrize("purge", [False, True])
def test_apply_retention_never_touches_a_path_outside_the_root(
    tmp_path: Path, purge: bool
) -> None:
    """A raw index line with a traversal id cannot delete outside ``runs/``."""
    root = tmp_path / "workspace"
    escaped = root / "outside"
    escaped.mkdir(parents=True)
    (escaped / "keep.txt").write_text("keep", encoding="utf-8")

    _make_run(root, "run-1", "case-a")
    target = results.index_path(root)
    unsafe = {
        "run_id": "../outside",
        "case_id": "case-a",
        "status": COMPLETED,
        "timestamp": TIMESTAMP,
        "metrics_path": results.INDEX_METRICS_PATH,
        "schema_version": results.SCHEMA_VERSION,
    }
    lines = target.read_text(encoding="utf-8").splitlines()
    lines.append(json.dumps(unsafe, sort_keys=True))
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = api.apply_retention(root, keep=1, purge=purge)

    assert result.pruned_runs == ()
    assert escaped.is_dir()
    assert (escaped / "keep.txt").is_file()
    assert _index_ids(root) == ["run-1"]


def test_cli_show_a_passing_run(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a", passed=True)
    runner = CliRunner()

    result = runner.invoke(app, ["show", "run-1", "--workspace", str(root)])

    assert result.exit_code == 0
    assert "run-1" in result.output
    assert "case-a" in result.output
    assert "pass" in result.output


def test_cli_show_a_failing_run(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a", passed=False)
    runner = CliRunner()

    result = runner.invoke(app, ["show", "run-1", "--workspace", str(root)])

    assert result.exit_code == 0
    assert "fail" in result.output


def test_cli_show_an_unknown_run_exits_2(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")
    runner = CliRunner()

    result = runner.invoke(app, ["show", "nope", "--workspace", str(root)])

    assert result.exit_code == 2


def test_cli_runs_lists_the_index(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-a", "case-a", passed=True)
    _make_run(root, "run-b", "case-b", passed=False)
    runner = CliRunner()

    result = runner.invoke(app, ["runs", "--workspace", str(root)])

    assert result.exit_code == 0
    assert "run-a" in result.output
    assert "run-b" in result.output

    filtered = runner.invoke(
        app, ["runs", "--workspace", str(root), "--case-id", "case-a"]
    )

    assert filtered.exit_code == 0
    assert "run-a" in filtered.output
    assert "run-b" not in filtered.output


def test_cli_prune_reports_the_counts(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _populate_case(root, "case-a", 22, "run")
    runner = CliRunner()

    result = runner.invoke(app, ["prune", "--workspace", str(root), "--keep", "20"])

    assert result.exit_code == 0
    assert "kept 22 runs" in result.output
    assert "archived 2 runs" in result.output
    assert "pruned 0 runs" in result.output
    assert len(_index_ids(root)) == 22

    purge_root = tmp_path / "purge"
    _populate_case(purge_root, "case-a", 22, "run")

    purged = runner.invoke(
        app, ["prune", "--workspace", str(purge_root), "--keep", "20", "--purge"]
    )

    assert purged.exit_code == 0
    assert "kept 20 runs" in purged.output
    assert "pruned 2 runs" in purged.output
    assert len(_index_ids(purge_root)) == 20


def test_cli_prune_rejects_a_bad_keep(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-1", "case-a")
    runner = CliRunner()

    result = runner.invoke(app, ["prune", "--workspace", str(root), "--keep", "0"])

    assert result.exit_code == 2


def test_cli_summary_prints_the_aggregate(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-pass", "case-a", passed=True)
    _make_run(root, "run-fail", "case-b", passed=False)
    runner = CliRunner()

    result = runner.invoke(app, ["summary", "--workspace", str(root)])

    assert result.exit_code == 0
    assert "suite_score" in result.output
    assert "pass_at_k" in result.output


def test_cli_report_writes_per_case_lines_and_summary(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-a", "case-a", passed=True)
    _make_run(root, "run-b", "case-b", passed=False)
    runner = CliRunner()
    target = tmp_path / "reports" / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert f"Evaluation report for {root}" in text
    assert "run-a case=case-a status=completed" in text
    assert "run-b case=case-b status=completed" in text
    assert "completed=2 failed=0 skipped=0 ungraded=0 grade-missing=0 total=2" in text


def test_cli_report_renders_an_empty_index(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert f"Evaluation report for {root}" in text
    assert "completed=0 failed=0 skipped=0 ungraded=0 grade-missing=0 total=0" in text
    assert "total=0 unindexed=0" in text


def test_cli_report_counts_ungraded_and_grade_missing(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-graded", "case-graded", passed=True, expects_grade=True)
    _make_run(root, "run-ungraded", "case-ungraded", passed=None, expects_grade=False)
    _make_run(root, "run-missing", "case-missing", passed=None, expects_grade=True)
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert f"Evaluation report for {root}" in text
    assert "completed=1 failed=0 skipped=0 ungraded=1 grade-missing=1 total=3" in text


def test_cli_report_lists_unindexed_run_directories(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-indexed", "case-a", passed=True)
    _make_unindexed_run(root, "run-unindexed", "case-b", passed=False, status=FAILED)
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert "run-indexed case=case-a status=completed" in text
    assert "run-unindexed case=case-b status=failed label=failed index=missing" in text
    assert "total=1 unindexed=1" in text


def test_cli_report_ignores_staging_and_sentinel_directories(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-a", "case-a", passed=True)
    runs = workspace.runs_dir(root)
    (runs / f"run-a{workspace.TMP_SUFFIX}").mkdir()
    (runs / "run-a.superseded").mkdir()
    (runs / "run-a.overwrite").mkdir()
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert "run-a case=case-a status=completed" in text
    assert "index=missing" not in text
    assert "total=1 unindexed=0" in text


def test_cli_report_flags_a_complete_run_missing_from_the_index(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    _make_run(root, "run-indexed", "case-a", passed=True)
    _make_unindexed_run(root, "run-complete", "case-c", passed=True, complete=True)
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert "run-complete case=case-c status=completed" in text
    assert "index=missing" in text
    assert "failed=0" in text
    assert "unindexed=1" in text


def test_cli_report_keeps_an_indexed_archived_run(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    run_path = _make_run(root, "run-archived", "case-a", status=COMPLETED)
    (run_path / workspace.ARCHIVED_MARKER_NAME).write_text("", encoding="utf-8")
    runner = CliRunner()
    target = tmp_path / "report.txt"

    result = runner.invoke(app, ["report", str(root), "-o", str(target)])

    assert result.exit_code == 0
    text = target.read_text(encoding="utf-8")
    assert "run-archived case=case-a status=completed" in text
    assert "index=missing" not in text
    assert "total=1 unindexed=0" in text


def test_retention_counts_distinct_run_ids_not_index_lines(tmp_path: Path) -> None:
    """A run listed twice must not shift the keep window onto another run."""
    root = tmp_path / "workspace"
    _make_run(root, "run-old", "case-a", passed=True)
    _make_run(root, "run-new", "case-a", passed=True)

    # A legacy index may list one run twice; append the first line raw so the
    # fixture never depends on whether the writer replaces duplicate lines.
    index_file = results.index_path(root)
    first_line = index_file.read_text(encoding="utf-8").splitlines()[0]
    with index_file.open("a", encoding="utf-8") as handle:
        handle.write(first_line + "\n")

    result = api.apply_retention(root, keep=1, purge=True)

    assert result.pruned_runs == ("run-new",)
    assert workspace.run_dir("run-old", root).is_dir()
    assert not workspace.run_dir("run-new", root).exists()
    assert [entry.run_id for entry in results.read_index(root)] == [
        "run-old",
        "run-old",
    ]
