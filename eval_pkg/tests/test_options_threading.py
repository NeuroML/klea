#!/usr/bin/env python3
"""Offline tests for entry-options threading through the evaluation harness.

Covers the ADR-0066 seam end to end without any network call: the case
loader's ``run_config.options`` validation, the run-level/case-level option
merge (:func:`klea_eval.run_manager.merged_options`), the identity
differentiation (ADR-0057), the ``run.json`` metadata round-trip (ADR-0059),
the HTTP runner's request body (ADR-0058), the ``pipeline.run_suite``
forwarding and the ``klea-eval run --option`` CLI parsing.

File: tests/test_options_threading.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from klea_eval import identity, pipeline, run_manager
from klea_eval.cases import TestCase, load_suite
from klea_eval.errors import CaseValidationError
from klea_eval.pipeline import PipelineConfigError, run_suite
from klea_eval.results import (
    ResultsError,
    RunMetadata,
    read_metadata,
    write_metadata,
)
from klea_eval.run_manager import RunContext, merged_options
from klea_eval.runners.http import HttpRunner
from klea_eval.ui.cli import app
from typer.testing import CliRunner

pytestmark = pytest.mark.eval

cli_runner = CliRunner()


# ---------------------------------------------------------------------------
# Suite fixtures
# ---------------------------------------------------------------------------
def _turn(
    turn_number: int = 1, role: str = "user", content: str = "Hello"
) -> dict[str, Any]:
    """Build a minimal valid turn payload."""
    return {"turn_number": turn_number, "role": role, "content": content}


def _case(
    case_id: str = "case-1",
    turns: list[dict[str, Any]] | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    """Build a minimal valid case payload, overridable per test."""
    payload: dict[str, Any] = {
        "case_id": case_id,
        "schema_version": "1.0",
        "description": "options fixture",
        "turns": turns if turns is not None else [_turn()],
    }
    payload.update(overrides)
    return payload


def _write_suite(path: Path, cases: list[dict[str, Any]]) -> Path:
    """Serialise ``cases`` as JSONL to ``path`` and return it."""
    lines = [json.dumps(case) for case in cases]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _valid_suite(tmp_path: Path, **overrides: Any) -> Path:
    """Return a one-case suite file, optionally overriding case fields."""
    return _write_suite(tmp_path / "suite.jsonl", [_case("case-1", **overrides)])


def _loaded_case(**run_config_fields: Any) -> TestCase:
    """Build a :class:`TestCase` carrying the given ``run_config`` fields."""
    run_config = dict(run_config_fields) if run_config_fields else None
    return TestCase(
        case_id="case-1",
        schema_version="1.0",
        description="options fixture",
        turns=(),
        run_config=run_config,
    )


# ---------------------------------------------------------------------------
# cases.py: run_config.options validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "options",
    [
        {"mode": "scientific"},
        {"access_level": "read_only", "retries": 2},
        {"temperature": 0.5},
        {"offline": True},
    ],
)
def test_run_config_options_accepts_a_scalar_mapping(
    tmp_path: Path, options: dict[str, Any]
) -> None:
    """A scalar mapping under run_config.options is accepted by the loader."""
    suite = _valid_suite(tmp_path, run_config={"options": options})

    loaded = load_suite(suite)

    assert loaded.cases[0].run_config == {"options": options}


@pytest.mark.parametrize(
    "options",
    [
        ["mode=scientific"],
        "mode=scientific",
        {"mode": ["scientific"]},
        {"mode": {"nested": "value"}},
        {"mode": None},
    ],
)
def test_run_config_options_rejects_non_scalar_shapes(
    tmp_path: Path, options: Any
) -> None:
    """A non-object options block or a non-scalar value is rejected."""
    suite = _valid_suite(tmp_path, run_config={"options": options})

    with pytest.raises(CaseValidationError) as excinfo:
        load_suite(suite)

    assert "run_config.options" in str(excinfo.value)


def test_run_config_options_rejects_an_empty_key(tmp_path: Path) -> None:
    """An empty option name is rejected naming the field."""
    suite = _valid_suite(tmp_path, run_config={"options": {"": "scientific"}})

    with pytest.raises(CaseValidationError) as excinfo:
        load_suite(suite)

    assert "run_config.options" in str(excinfo.value)


# ---------------------------------------------------------------------------
# run_manager.merged_options: merge precedence
# ---------------------------------------------------------------------------
def test_merged_options_lets_case_level_win() -> None:
    """A case's run_config.options override the run-level value."""
    case = _loaded_case(options={"mode": "scientific", "temperature": 0.2})

    merged = merged_options({"mode": "general", "access_level": "read_only"}, case)

    assert merged == {
        "mode": "scientific",
        "access_level": "read_only",
        "temperature": 0.2,
    }


def test_merged_options_copies_run_level_when_case_declares_none() -> None:
    """Without case-level options the run-level mapping survives unchanged."""
    assert merged_options({"mode": "scientific"}, _loaded_case()) == {
        "mode": "scientific"
    }


def test_merged_options_is_empty_without_any_options() -> None:
    """No run-level and no case-level options yields an empty mapping."""
    assert merged_options(None, _loaded_case()) == {}


# ---------------------------------------------------------------------------
# identity: options differentiation
# ---------------------------------------------------------------------------
def test_identity_differs_when_options_differ() -> None:
    """Two option sets for one case and seed derive distinct run ids."""
    general = identity.derive_identity("case-1", "0", options={"mode": "general"})
    scientific = identity.derive_identity("case-1", "0", options={"mode": "scientific"})

    assert general.run_id != scientific.run_id
    assert general.user_id == scientific.user_id


def test_identity_is_unchanged_when_options_are_absent() -> None:
    """An absent or empty option set keeps the options-free run id."""
    baseline = identity.derive_identity("case-1", "0")

    absent = identity.derive_identity("case-1", "0", options=None)
    empty = identity.derive_identity("case-1", "0", options={})

    assert absent.run_id == baseline.run_id
    assert empty.run_id == baseline.run_id


def test_identity_options_canonicalise_key_order() -> None:
    """The same options in a different key order derive one run id."""
    first = identity.derive_identity(
        "case-1", "0", options={"mode": "scientific", "access_level": "full"}
    )
    second = identity.derive_identity(
        "case-1", "0", options={"access_level": "full", "mode": "scientific"}
    )

    assert first.run_id == second.run_id


# ---------------------------------------------------------------------------
# results.RunMetadata: options round-trip
# ---------------------------------------------------------------------------
def test_run_metadata_round_trips_options(tmp_path: Path) -> None:
    """The options mapping survives to_dict/from_dict and disk storage."""
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    metadata = RunMetadata(
        run_id="run-1",
        case_id="case-1",
        status="completed",
        options={"mode": "scientific"},
    )

    assert metadata.to_dict()["options"] == {"mode": "scientific"}
    assert RunMetadata.from_dict(metadata.to_dict()) == metadata

    written = write_metadata(run_dir, metadata)
    assert written.options == {"mode": "scientific"}
    assert read_metadata(run_dir).options == {"mode": "scientific"}


def test_run_metadata_defaults_options_to_an_empty_mapping() -> None:
    """A run without options records an empty options mapping."""
    metadata = RunMetadata(run_id="run-1", case_id="case-1", status="completed")

    assert metadata.options == {}
    assert metadata.to_dict()["options"] == {}
    legacy = {"run_id": "run-1", "case_id": "case-1", "status": "completed"}
    assert RunMetadata.from_dict(legacy).options == {}


def test_run_metadata_rejects_a_non_object_options_field() -> None:
    """A non-object options value in run.json is a storage error."""
    with pytest.raises(ResultsError):
        RunMetadata.from_dict(
            {
                "run_id": "run-1",
                "case_id": "case-1",
                "status": "completed",
                "options": ["mode=scientific"],
            }
        )


# ---------------------------------------------------------------------------
# runners.http: request-body options
# ---------------------------------------------------------------------------
@dataclass
class FakeTurn:
    """Minimal stand-in for a loaded case turn."""

    turn_number: int = 1
    role: str = "user"
    input: str = "Write notes.txt"


class _BodyStream(httpx.AsyncByteStream):
    """An async byte stream holding a whole response body."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._body

    async def aclose(self) -> None:
        return None


class _StubTransport(httpx.AsyncBaseTransport):
    """An async transport answering every request from a callable."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self._handler = handler
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        response = self._handler(request)
        response.request = request
        return response


def _frame(event: str, payload: dict[str, object]) -> str:
    """Render one SSE frame."""
    return f"event: {event}\ndata: {json.dumps(payload)}\n\n"


def _complete_stream() -> str:
    """Return a one-event SSE body that completes a turn."""
    return _frame("complete", {"type": "complete", "message_for_user": "ok"})


def _stream_handler(text: str) -> Callable[[httpx.Request], httpx.Response]:
    """Return a stub handler answering with the given SSE body."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            stream=_BodyStream(text.encode("utf-8")),
            headers={"content-type": "text/event-stream"},
        )

    return handler


def _context(tmp_path: Path, options: dict[str, Any] | None = None) -> RunContext:
    """Build a :class:`RunContext` for ``tmp_path``, optionally with options."""
    return RunContext(
        identity=identity.derive_identity("case-1", "0"),
        harness_seed="0",
        workspace_root=tmp_path,
        run_dir=tmp_path / "run",
        fixture_base=tmp_path,
        options=options,
    )


def _run_turn(http_runner: HttpRunner, context: RunContext) -> Any:
    """Run one turn of ``http_runner`` against its stub transport."""
    turn: Any = FakeTurn()
    return asyncio.run(http_runner.run_turn(context, turn))


def test_http_runner_sends_a_top_level_options_mapping(tmp_path: Path) -> None:
    """Context options override runner options in the request body."""
    transport = _StubTransport(_stream_handler(_complete_stream()))
    http_runner = HttpRunner(
        "http://test.local", transport=transport, options={"mode": "scientific"}
    )
    context = _context(tmp_path, options={"mode": "general", "access_level": "full"})

    _run_turn(http_runner, context)

    sent = json.loads(transport.requests[0].content)
    assert sent["options"] == {"mode": "general", "access_level": "full"}


def test_http_runner_option_sets_merge(tmp_path: Path) -> None:
    """Runner-level and context-level options merge into one mapping."""
    transport = _StubTransport(_stream_handler(_complete_stream()))
    http_runner = HttpRunner(
        "http://test.local", transport=transport, options={"access_level": "read_only"}
    )
    context = _context(tmp_path, options={"mode": "scientific"})

    _run_turn(http_runner, context)

    sent = json.loads(transport.requests[0].content)
    assert sent["options"] == {
        "access_level": "read_only",
        "mode": "scientific",
    }


def test_http_runner_omits_options_when_none_are_set(tmp_path: Path) -> None:
    """A turn with no options carries no options key at all."""
    transport = _StubTransport(_stream_handler(_complete_stream()))
    http_runner = HttpRunner("http://test.local", transport=transport)

    _run_turn(http_runner, _context(tmp_path))

    sent = json.loads(transport.requests[0].content)
    assert "options" not in sent


# ---------------------------------------------------------------------------
# pipeline.run_suite: options forwarding
# ---------------------------------------------------------------------------
def _fake_execute(context: RunContext, turn: Any) -> dict[str, Any]:
    """Turn executor that never touches the network."""
    return {
        "turn_number": turn.turn_number,
        "role": turn.role,
        "output": "ok",
        "status": "completed",
    }


def test_run_suite_forwards_options_into_identity_and_start_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Suite options enter the derived identity and the run manager."""
    suite = _valid_suite(tmp_path, run_config={"options": {"mode": "scientific"}})
    calls: dict[str, dict[str, Any]] = {}
    real_derive = identity.derive_identity

    def recording_derive(case_id: str, harness_seed: Any, **kwargs: Any) -> Any:
        derived = real_derive(case_id, harness_seed, **kwargs)
        calls["derive"] = {"kwargs": kwargs, "run_id": derived.run_id}
        return derived

    def fake_start_run(
        case: TestCase,
        fixture_base: Any,
        workspace_root: Any,
        harness_seed: Any = None,
        **kwargs: Any,
    ) -> RunContext:
        calls["start_run"] = {"kwargs": kwargs}
        raise run_manager.RunPreparationError("stop before execution")

    monkeypatch.setattr(identity, "derive_identity", recording_derive)
    monkeypatch.setattr(run_manager, "start_run", fake_start_run)

    result = run_suite(
        suite,
        workspace_root=tmp_path,
        execute_turn=_fake_execute,
        options={"mode": "general", "access_level": "read_only"},
    )

    expected_merged = {"mode": "scientific", "access_level": "read_only"}
    assert calls["derive"]["kwargs"]["options"] == expected_merged
    assert calls["start_run"]["kwargs"]["options"] == {
        "mode": "general",
        "access_level": "read_only",
    }
    expected = real_derive("case-1", "0", options=expected_merged)
    assert calls["derive"]["run_id"] == expected.run_id
    assert result.runs[0].status == run_manager.STATUS_FAILED


@pytest.mark.parametrize(
    "options",
    [
        ["mode=scientific"],
        "mode=scientific",
        {"": "scientific"},
        {1: "scientific"},
        {"mode": ["scientific"]},
        {"mode": None},
    ],
)
def test_run_suite_rejects_malformed_options(tmp_path: Path, options: Any) -> None:
    """A malformed suite-wide options argument is a configuration error."""
    suite = _valid_suite(tmp_path)

    with pytest.raises(PipelineConfigError):
        run_suite(
            suite,
            workspace_root=tmp_path,
            execute_turn=_fake_execute,
            options=options,
        )


# ---------------------------------------------------------------------------
# CLI: --option parsing and forwarding
# ---------------------------------------------------------------------------
class StubCase:
    """Just enough of a case run for the CLI to render."""

    def __init__(
        self,
        case_id: str,
        passed: bool,
        status: str = "completed",
        expects_grade: bool = False,
    ) -> None:
        self.case_id = case_id
        self.status = status
        self.expects_grade = expects_grade
        self.metrics = SimpleNamespace(task_success=passed)


class StubResult:
    """Just enough of a suite result for the CLI to render."""

    def __init__(self, cases: list[StubCase]) -> None:
        self.runs = tuple(cases)

    @property
    def exit_code(self) -> int:
        return 0 if all(case.metrics.task_success for case in self.runs) else 1


def _stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace ``klea_eval.pipeline.run_suite`` with a recording stub."""
    recorded: dict[str, Any] = {}

    def fake_run_suite(suite: str, **kwargs: Any) -> StubResult:
        recorded["suite"] = suite
        recorded["kwargs"] = kwargs
        return StubResult([StubCase("case-1", True)])

    monkeypatch.setattr(pipeline, "run_suite", fake_run_suite)
    return recorded


def _cli(arguments: list[str]) -> Any:
    """Invoke the evaluation CLI with ``arguments``."""
    return cli_runner.invoke(app, arguments)


def _combined(result: Any) -> str:
    """Return stdout and stderr together, whatever click version is installed."""
    text = result.output or ""
    stderr = getattr(result, "stderr", "") or ""
    return text + stderr


def test_cli_run_forwards_options_to_the_pipeline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeated --option flags accumulate into one forwarded mapping."""
    recorded = _stub_pipeline(monkeypatch)

    result = _cli(
        [
            "run",
            str(_valid_suite(tmp_path)),
            "-u",
            "http://example.test",
            "-w",
            str(tmp_path),
            "--option",
            "mode=scientific",
            "--option",
            "access_level=read_only",
        ]
    )

    assert result.exit_code == 0, _combined(result)
    assert recorded["kwargs"]["options"] == {
        "mode": "scientific",
        "access_level": "read_only",
    }


def test_cli_run_keeps_equals_signs_in_an_option_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An option entry splits on its first '=' only."""
    recorded = _stub_pipeline(monkeypatch)

    result = _cli(
        [
            "run",
            str(_valid_suite(tmp_path)),
            "-u",
            "http://example.test",
            "-w",
            str(tmp_path),
            "--option",
            "filter=a=b",
        ]
    )

    assert result.exit_code == 0, _combined(result)
    assert recorded["kwargs"]["options"] == {"filter": "a=b"}


def test_cli_run_without_option_forwards_no_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No --option forwards ``None`` instead of an empty mapping."""
    recorded = _stub_pipeline(monkeypatch)

    result = _cli(
        [
            "run",
            str(_valid_suite(tmp_path)),
            "-u",
            "http://example.test",
            "-w",
            str(tmp_path),
        ]
    )

    assert result.exit_code == 0, _combined(result)
    assert recorded["kwargs"]["options"] is None


@pytest.mark.parametrize("entry", ["mode", "=scientific", "mode=", " = x"])
def test_cli_run_rejects_a_malformed_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """A malformed --option entry exits 2 before the pipeline is called."""
    recorded = _stub_pipeline(monkeypatch)

    result = _cli(
        [
            "run",
            str(_valid_suite(tmp_path)),
            "-u",
            "http://example.test",
            "-w",
            str(tmp_path),
            "--option",
            entry,
        ]
    )

    combined = _combined(result)
    assert result.exit_code == 2, combined
    assert f"error: --option expects KEY=VALUE, got '{entry}'" in combined
    assert recorded == {}


def test_cli_run_rejects_a_duplicate_option_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeating an --option key exits 2 instead of silently overwriting."""
    recorded = _stub_pipeline(monkeypatch)

    result = _cli(
        [
            "run",
            str(_valid_suite(tmp_path)),
            "-u",
            "http://example.test",
            "-w",
            str(tmp_path),
            "--option",
            "mode=general",
            "--option",
            "mode=scientific",
        ]
    )

    combined = _combined(result)
    assert result.exit_code == 2, combined
    assert "error: --option key 'mode' given more than once" in combined
    assert recorded == {}
