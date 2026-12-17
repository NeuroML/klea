# Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""Command line interface for the Klea evaluation harness.

``setup.cfg`` points the ``klea-eval`` console script at the module level
``app`` object defined here.

Nothing heavy is imported at module level: the harness, its runners and the
reporting stack cost seconds to import, and ``--help`` plus the lightweight
commands must stay instant.
"""

import logging

import typer

logger = logging.getLogger(__name__)

#: Accepted ``--log-level`` values, mapped to the :mod:`logging` constants.
_LOG_LEVELS: dict[str, int] = {
    "CRITICAL": logging.CRITICAL,
    "ERROR": logging.ERROR,
    "WARNING": logging.WARNING,
    "INFO": logging.INFO,
    "DEBUG": logging.DEBUG,
    "NOTSET": logging.NOTSET,
}

app = typer.Typer(
    name="klea-eval",
    help="Run, score and report on the Klea evaluations (ADRs 0056-0060).",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def main(
    debug: bool = typer.Option(
        False,
        "--debug",
        help="Enable verbose debug logging.",
    ),
    log_level: str = typer.Option(
        "INFO",
        "--log-level",
        envvar="KLEA_LOG_LEVEL",
        help="Logging level (defaults to $KLEA_LOG_LEVEL).",
    ),
) -> None:
    """Shared setup for every ``klea-eval`` invocation."""
    if debug:
        level = logging.DEBUG
    else:
        # An unrecognised level is a configuration fault, not a silent fallback:
        # the name is checked against the accepted set and rejected with code 2,
        # like the other run-configuration faults.  ``--log-level`` also takes
        # $KLEA_LOG_LEVEL through its ``envvar``, so the same check covers both.
        requested = log_level.strip().upper()
        resolved = _LOG_LEVELS.get(requested)
        if resolved is None:
            typer.echo(
                f"error: unknown --log-level '{log_level}'; expected one of "
                f"{', '.join(_LOG_LEVELS)}",
                err=True,
            )
            raise typer.Exit(code=2)
        level = resolved
    logging.basicConfig(level=level)
    logger.debug("klea-eval: start")


@app.command()
def version() -> None:
    """Print the installed klea-eval version."""
    # Deferred import: keeps the package import graph out of --help and out of
    # the commands that do not need the harness at all.
    from klea_eval import __version__

    typer.echo(__version__)


def _parse_model_overrides(entries: list[str]) -> dict[str, str]:
    """Parse repeatable ``ROLE=MODEL`` options into a role-to-model mapping."""
    overrides: dict[str, str] = {}
    for entry in entries:
        role, separator, model = entry.partition("=")
        role_text = role.strip()
        model_text = model.strip()
        if not separator or not role_text or not model_text:
            # A malformed pair is a run-configuration fault, so it exits like
            # the missing base URL: code 2, message on stderr.
            typer.echo(f"error: --model expects ROLE=MODEL, got '{entry}'", err=True)
            raise typer.Exit(code=2)
        overrides[role_text] = model_text

    return overrides


def _parse_options(entries: list[str]) -> dict[str, str]:
    """Parse repeatable ``--option KEY=VALUE`` entries into a mapping.

    Each entry is split on its first ``=``, so a value may itself contain
    ``=``.  A malformed entry (no ``=``, an empty key or an empty value) or a
    repeated key is a run-configuration fault, so it exits like the missing
    base URL: code 2, message on stderr (ADR-0066).
    """
    options: dict[str, str] = {}
    for entry in entries:
        key, separator, value = entry.partition("=")
        key_text = key.strip()
        value_text = value.strip()
        if not separator or not key_text or not value_text:
            typer.echo(f"error: --option expects KEY=VALUE, got '{entry}'", err=True)
            raise typer.Exit(code=2)
        if key_text in options:
            typer.echo(
                f"error: --option key '{key_text}' given more than once", err=True
            )
            raise typer.Exit(code=2)
        options[key_text] = value_text

    return options


def _resolve_workspace_root(workspace: str | None) -> str:
    """Resolve a ``--workspace`` value to the shared workspace root.

    ``None`` (no flag) defers to the shared resolver, which honours
    ``$KLEA_EVAL_WORKSPACE`` and otherwise falls back to
    ``~/.local/share/klea-eval``, so every command reads and writes the same
    root.
    """
    # Deferred imports: the workspace layer is not needed to render --help or
    # to run the lightweight commands.
    from pathlib import Path

    from klea_eval.workspace import workspace_root

    return str(workspace_root(Path(workspace) if workspace else None))


@app.command()
def run(
    suite: str = typer.Argument(..., help="Path to the JSONL suite to run."),
    workspace: str | None = typer.Option(
        None,
        "--workspace",
        "-w",
        help=(
            "Directory to write run artefacts into (defaults to "
            "$KLEA_EVAL_WORKSPACE, else ~/.local/share/klea-eval)."
        ),
    ),
    base_url: str = typer.Option(
        "",
        "--base-url",
        "-u",
        envvar="KLEA_EVAL_BASE_URL",
        help="Base URL of the model endpoint (defaults to $KLEA_EVAL_BASE_URL).",
    ),
    endpoint: str = typer.Option(
        "/query/stream",
        "--endpoint",
        help=(
            "Model endpoint path appended to --base-url.  Defaults to "
            "/query/stream, the SSE route that klea-serve and klea-rag-serve "
            "both expose and the one klea_eval.runners.http targets; pass "
            "this flag for any other surface."
        ),
    ),
    timeout: float = typer.Option(
        60.0,
        "--timeout",
        help="Per-request timeout in seconds.",
    ),
    harness_seed: int | None = typer.Option(
        None,
        "--harness-seed",
        "-s",
        help=(
            "Seed for the deterministic harness.  Defaults to the case's own "
            "run_config.harness_seed when omitted; an explicit value overrides it."
        ),
    ),
    max_attempts: int = typer.Option(
        3,
        "--max-attempts",
        help="Maximum attempts per case before giving up.",
    ),
    overwrite: bool = typer.Option(
        False,
        "--overwrite",
        help="Overwrite an existing workspace instead of failing.",
    ),
    model: list[str] = typer.Option(  # noqa: B008
        [],
        "-m",
        "--model",
        metavar="ROLE=MODEL",
        help=(
            "Override a model role for this run (repeatable), e.g. "
            "-m chat=openai:gpt-4o."
        ),
    ),
    option: list[str] = typer.Option(  # noqa: B008
        [],
        "--option",
        metavar="KEY=VALUE",
        help=(
            "Entry option sent with every turn request (repeatable), e.g. "
            "--option mode=scientific."
        ),
    ),
) -> None:
    """Run a JSONL evaluation suite end to end (ADR-0056)."""
    # Deferred imports: the pipeline pulls in the model client, the HTTP stack
    # and the reporting renderers, which are slow to import and are not needed
    # to render --help or to run the lightweight commands.
    from klea_eval.errors import CaseValidationError
    from klea_eval.pipeline import (
        PipelineConfigError,
        PipelineError,
        run_suite,
    )

    logger.debug("klea-eval: running suite %s", suite)
    if not base_url:
        typer.echo(
            "error: no base URL configured; pass --base-url or set $KLEA_EVAL_BASE_URL",
            err=True,
        )
        raise typer.Exit(code=2)

    overrides = _parse_model_overrides(model)
    options = _parse_options(option)
    workspace_root = _resolve_workspace_root(workspace)
    logger.debug(f"{workspace_root = }")

    try:
        result = run_suite(
            suite,
            workspace_root=workspace_root,
            base_url=base_url,
            endpoint=endpoint,
            timeout=timeout,
            harness_seed=harness_seed,
            max_attempts=max_attempts,
            overwrite=overwrite,
            model_overrides=overrides or None,
            options=options or None,
        )
    except (PipelineConfigError, CaseValidationError) as error:
        # ``str()`` renders the precise fault; configuration faults exit 2.
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error
    except PipelineError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error

    # The label vocabulary lives in the shared helper so the CLI, the report
    # and the scorers cannot drift apart.
    from klea_eval import labels

    for case_run in result.runs:
        metrics = case_run.metrics
        label = labels.classify_case(
            status=case_run.status,
            task_success=metrics.task_success if metrics is not None else None,
            expects_grade=case_run.expects_grade,
        )
        typer.echo(f"{case_run.case_id}: {label}")

    raise typer.Exit(code=result.exit_code)


@app.command()
def report(
    workspace: str = typer.Argument(
        ...,
        help=(
            "Workspace root holding runs/index.jsonl "
            "(the same path passed to run --workspace)."
        ),
    ),
    output: str = typer.Option(
        "-",
        "--output",
        "-o",
        help="Where to write the report; '-' means standard output.",
    ),
) -> None:
    """Render a report from the runs of an evaluation workspace root."""
    # Deferred import: the reporting stack pulls in the renderers and is only
    # needed once a command actually renders something.
    from klea_eval.metrics import MetricsError
    from klea_eval.reporting import write_report
    from klea_eval.results import ResultsError, read_index

    logger.debug("klea-eval: rendering report for workspace %s", workspace)
    try:
        # A damaged index is a real fault for a report, so it is read strictly:
        # a skipped line must not silently drop a run from the rendered report.
        read_index(workspace, strict=True)
        write_report(workspace, output)
    except (ResultsError, MetricsError, OSError) as error:
        # An unsupported or corrupt index is a real fault, never a traceback.
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error


@app.command()
def validate(
    suite: str = typer.Argument(..., help="Path to the JSONL suite to validate."),
) -> None:
    """Validate a JSONL test suite without running it (ADR-0056)."""
    # Deferred imports: the loader only needs the standard library, but the CLI
    # keeps every command body light so importing the module (and rendering
    # --help) never walks the harness import graph.
    from klea_eval.cases import load_suite
    from klea_eval.errors import CaseValidationError

    logger.debug("klea-eval: validating suite %s", suite)
    try:
        loaded = load_suite(suite)
    except CaseValidationError as error:
        # ``str()`` renders ``<source>:<line>: <message>`` per ADR-0056.
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error

    typer.echo(f"{loaded.source}: {len(loaded.cases)} cases valid")


@app.command()
def show(
    run_id: str = typer.Argument(..., help="Identifier of the stored run to show."),
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help=(
            "Workspace holding the runs (defaults to $KLEA_EVAL_WORKSPACE, "
            "else ~/.local/share/klea-eval)."
        ),
    ),
) -> None:
    """Show one stored run read back through the API (P8)."""
    # Deferred import: the API composes the results, metrics and scoring
    # modules (plus the workspace layer), which --help and the lightweight
    # commands must not pull in.
    from klea_eval.api import ApiError, get_run

    logger.debug("klea-eval: showing run %s", run_id)
    try:
        record = get_run(run_id, workspace or None)
    except ApiError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error

    outcome = "pass" if record.passed else "fail"
    typer.echo(f"{record.run_id}: {record.case_id} {record.status} {outcome}")


@app.command()
def runs(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help=(
            "Workspace holding the runs (defaults to $KLEA_EVAL_WORKSPACE, "
            "else ~/.local/share/klea-eval)."
        ),
    ),
    case_id: str = typer.Option(
        "",
        "--case-id",
        help="Only list the runs of this case.",
    ),
    status: str = typer.Option(
        "",
        "--status",
        help="Only list the runs with this status.",
    ),
) -> None:
    """List the stored runs from the run index (P8)."""
    # Deferred import: only the index reader is needed here, and the API module
    # stays out of the import graph of the lightweight commands.
    from klea_eval.api import list_runs

    logger.debug("klea-eval: listing runs")
    entries = list_runs(
        workspace or None,
        case_id=case_id or None,
        status=status or None,
    )
    for entry in entries:
        typer.echo(f"{entry.run_id} {entry.case_id} {entry.status} {entry.timestamp}")


@app.command()
def prune(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help=(
            "Workspace holding the runs (defaults to $KLEA_EVAL_WORKSPACE, "
            "else ~/.local/share/klea-eval)."
        ),
    ),
    keep: int = typer.Option(
        20,
        "--keep",
        "-k",
        help="Number of completed runs kept per case.",
    ),
    purge: bool = typer.Option(
        False,
        "--purge/--no-purge",
        help=(
            "Delete the whole directory of an older run and drop its index line "
            "instead of archiving it (the default keeps run.json, metrics.jsonl "
            "and the index line)."
        ),
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be archived or purged without touching the disk.",
    ),
) -> None:
    """Apply the ADR-0059 retention policy to the stored runs (P8).

    Archiving is the default: a run beyond the window loses only its
    ``workspace/`` tree and keeps its ``run.json``, ``metrics.jsonl`` and index
    line.  ``--purge`` removes the whole directory instead.  Retention only ever
    runs from this explicit command, never implicitly from a run.
    """
    # Deferred import: retention archives or purges directories and rewrites the
    # index, so the API and results stack are only imported once this command
    # actually runs, keeping --help and the lightweight commands instant.
    from klea_eval.api import ApiError, apply_retention
    from klea_eval.metrics import MetricsError
    from klea_eval.results import ResultsError, read_index

    logger.debug("klea-eval: pruning runs, keep=%d, purge=%s", keep, purge)
    try:
        # A damaged index is a real fault for retention, so it is read strictly:
        # archiving or purging must never act on a partially read index.
        read_index(workspace or None, strict=True)
        result = apply_retention(
            workspace or None,
            keep=keep,
            purge=purge,
            dry_run=dry_run,
        )
    except (ApiError, ResultsError, MetricsError, OSError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error

    summary = (
        f"kept {len(result.kept_runs)} runs, "
        f"archived {len(result.archived_runs)} runs, "
        f"pruned {len(result.pruned_runs)} runs"
    )
    if dry_run:
        summary = f"dry-run: {summary}"
    typer.echo(summary)


@app.command()
def check(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help=(
            "Workspace root holding the runs directory (defaults to "
            "$KLEA_EVAL_WORKSPACE, else ~/.local/share/klea-eval)."
        ),
    ),
    repair: bool = typer.Option(
        False,
        "--repair/--no-repair",
        help="Repair the drift that is found instead of only reporting it.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the findings as one JSON document instead of text lines.",
    ),
) -> None:
    """Check the run index against the run directories (ADR-0059)."""
    import json

    # Deferred imports: the check reads the index, the run directories and the
    # run metadata, so the API and the results stack are only imported once
    # this command actually runs, keeping --help and the lightweight commands
    # instant.
    from klea_eval.api import ApiError, check_consistency
    from klea_eval.results import ResultsError

    logger.debug("klea-eval: checking the run index, repair=%s", repair)
    try:
        result = check_consistency(workspace or None, repair=repair)
    except (ApiError, ResultsError) as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error

    if as_json:
        typer.echo(json.dumps(result.to_dict(), sort_keys=True))
    else:
        findings = (
            ("missing", result.missing_entries),
            ("orphan", result.orphan_entries),
            ("duplicate", result.duplicate_entries),
            ("unmarked", result.unmarked_directories),
            ("staging", result.staging_directories),
            ("archived", result.archived_directories),
            ("unrepairable", result.unrepairable_entries),
        )
        for label, run_ids in findings:
            if run_ids:
                typer.echo(f"{label}: {', '.join(run_ids)}")

        if (
            result.has_drift
            or result.staging_directories
            or result.unrepairable_entries
        ):
            typer.echo(
                f"checked runs: {len(result.missing_entries)} missing, "
                f"{len(result.orphan_entries)} orphan, "
                f"{len(result.duplicate_entries)} duplicate, "
                f"{len(result.unmarked_directories)} unmarked, "
                f"{len(result.staging_directories)} staging, "
                f"{len(result.archived_directories)} archived"
            )
        else:
            typer.echo("index consistent")

    # Drift a repair cannot fix (an unmarked directory, an unreadable run.json)
    # outranks the check-only signal, because that state needs an operator.
    if result.unrepairable:
        raise typer.Exit(code=3)
    if result.has_drift and not repair:
        raise typer.Exit(code=1)
    raise typer.Exit(code=0)


@app.command()
def summary(
    workspace: str = typer.Option(
        "",
        "--workspace",
        "-w",
        help=(
            "Workspace holding the runs (defaults to $KLEA_EVAL_WORKSPACE, "
            "else ~/.local/share/klea-eval)."
        ),
    ),
    k: int = typer.Option(
        1,
        "--k",
        help="Attempts per case inspected by pass_at_k.",
    ),
) -> None:
    """Print the suite-level aggregate of the stored runs (P8)."""
    # Deferred import: the aggregate reads the per-run metrics, which are only
    # needed once this command actually summarises something.
    from klea_eval.api import ApiError, suite_summary
    from klea_eval.metrics import MetricsError
    from klea_eval.results import ResultsError, read_index
    from klea_eval.scoring import ScoringError

    logger.debug("klea-eval: summarising the suite, k=%d", k)
    try:
        # A damaged index is a real fault for an aggregate, so it is read
        # strictly: a skipped line must not silently shrink the suite score.
        read_index(workspace or None, strict=True)
        aggregate = suite_summary(workspace or None, k=k)
    except (ApiError, ResultsError, MetricsError, ScoringError, OSError) as error:
        # A schema violation in a stored run is a real error, never a quiet 0.0.
        typer.echo(str(error), err=True)
        raise typer.Exit(code=2) from error
    typer.echo(f"suite_score: {aggregate.suite_score:.4f}")
    typer.echo(f"pass_at_k: {aggregate.pass_at_k:.4f}")
    ratio = aggregate.input_output_ratio
    typer.echo(
        f"input_output_ratio: {ratio:.4f}"
        if ratio is not None
        else "input_output_ratio: n/a"
    )
    # The peak spans every call a turn made, retried calls included, so it is a
    # retry-merged upper bound rather than the context size of one attempt.
    peak = aggregate.peak_context_tokens
    typer.echo(f"llm_calls: {aggregate.llm_calls}")
    typer.echo(
        f"peak_context_tokens: {peak}"
        if peak is not None
        else "peak_context_tokens: n/a"
    )
    # The rate is the mean of the per-case first-try rates and stays ``n/a``
    # when no case carried an evaluator verdict at all.
    rate = aggregate.first_try_pass_rate
    typer.echo(f"evaluator_retry_total: {aggregate.evaluator_retry_total}")
    typer.echo(
        f"first_try_pass_rate: {rate:.4f}"
        if rate is not None
        else "first_try_pass_rate: n/a"
    )


if __name__ == "__main__":
    app()
