"""Tests for the ``Retrieving evidence`` node (ADR-0065).

These tests are fully self-contained: the node is constructed with a fabricated
stores-catalogue configuration and an injected deterministic lookup, so no LLM,
network or real retriever store is ever touched.

File: tests/test_retrieving_evidence.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, cast

import pytest
from klea_agent.nodes.retrieving_evidence import (
    CORPUS_COVERAGE_DOMAIN_MAX_CHARS,
    CORPUS_COVERAGE_TOTAL_MAX_CHARS,
    CORPUS_COVERAGE_UNKNOWN,
    EVIDENCE_HIT_TEXT_MAX_CHARS,
    MAX_EVIDENCE_HITS,
    MAX_RETRIEVALS,
    RetrievingEvidence,
    _bounded_hit_text,
    build_corpus_coverage,
)
from klea_agent.nodes.verifying_claims import CANNOT_GROUND_QUESTION
from klea_agent.schemas import (
    KleaAgentState,
    PlanSchema,
    StepEvidence,
    StepEvidenceRecord,
    StepSchema,
)
from klea_utils.stores.config import RetrieverConfig
from langchain_core.messages import AIMessage
from pydantic import ValidationError

LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


def _catalogue() -> RetrieverConfig:
    """Build a fabricated two-domain stores catalogue (no backend configured)."""
    return RetrieverConfig(
        domains={
            "papers": {"description": "Peer-reviewed papers"},
            "docs": {"description": "Project documentation"},
        }
    )


class _RecordingLookup:
    """Injected lookup fake that records its calls and returns canned hits."""

    def __init__(
        self,
        hits: list[dict[str, Any]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.hits = (
            hits if hits is not None else [{"file_name": "a.md", "headings": ["Intro"]}]
        )
        self.error = error
        self.calls: list[dict[str, str]] = []

    def __call__(self, *, query: str, domain: str) -> list[dict[str, Any]]:
        self.calls.append({"query": query, "domain": domain})
        if self.error is not None:
            raise self.error
        return list(self.hits)


class _SelectiveLookup(_RecordingLookup):
    """Injected lookup fake that returns different hits per catalogue domain."""

    def __init__(self, hits_by_domain: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(hits=[])
        self.hits_by_domain = hits_by_domain

    def __call__(self, *, query: str, domain: str) -> list[dict[str, Any]]:
        self.calls.append({"query": query, "domain": domain})
        return list(self.hits_by_domain.get(domain, []))


class _Doc:
    """Minimal hashable LangChain-style document for the fusion tests."""

    def __init__(self, file_name: str, headings: tuple[str, ...] | list[str] = ()):
        self.page_content = f"Content of {file_name}"
        self.metadata = {
            "file_name": file_name,
            "headings": list(headings),
        }


class _FakeManager:
    """Fake retriever manager exposing ``source_label`` and ``retrieve``."""

    def __init__(
        self,
        source_label: str,
        hits: list[tuple[_Doc, float]] | None = None,
        error: Exception | None = None,
    ) -> None:
        self.source_label = source_label
        self._hits = list(hits or [])
        self._error = error
        self.calls: list[tuple[str, str]] = []

    def retrieve(self, domain: str, query: str) -> list[tuple[_Doc, float]]:
        self.calls.append((domain, query))
        if self._error is not None:
            raise self._error
        return list(self._hits)


def _agent_node(
    *,
    retriever_config: RetrieverConfig | None = None,
    lookup: _RecordingLookup | None = None,
) -> RetrievingEvidence:
    """Construct the node with a logger, fake models and a fake lookup."""
    return RetrievingEvidence(
        logger=LOGGER,
        label="Retrieving evidence",
        llm_models={"chat": object()},
        retriever_config=(
            retriever_config if retriever_config is not None else _catalogue()
        ),
        lookup=lookup if lookup is not None else _RecordingLookup(),
    )


def _state(
    *,
    step_numbers: tuple[int, ...] = (1,),
    done: tuple[int, ...] = (),
    attempts: dict[int, int] | None = None,
) -> KleaAgentState:
    """Build a graph state whose plan carries one round of pending steps."""
    steps = [
        StepSchema(
            step_number=number,
            summary=f"Retrieve supporting evidence for step {number}",
            success_criteria="Evidence is located",
            kind="tool",
            status="done" if number in done else "pending",
        )
        for number in step_numbers
    ]
    state = KleaAgentState(plan=PlanSchema(status="in_progress", step_list=steps))
    if attempts is not None:
        state.step_evidence = {
            number: StepEvidenceRecord(required=True, attempts=count)
            for number, count in attempts.items()
        }
    return state


def _step(
    step_number: int,
    *,
    evidence_required: bool = False,
    domain: str = "papers",
    query: str = "",
    reason: str = "",
) -> dict[str, Any]:
    """Return one per-step decision dict (the round schema coerces it)."""
    return {
        "step_number": step_number,
        "evidence_required": evidence_required,
        "domain": domain,
        "query": query,
        "reason": reason,
    }


def _dispute_record(flag: str, step_number: int = 1) -> Any:
    """Return one verified claim record carrying *flag* as its dispute."""
    from klea_agent.schemas import ClaimVerification, StoreClaimSource

    return ClaimVerification(
        step_number=step_number,
        claim="X causes Y",
        source=StoreClaimSource(domain="papers", file_name="a.md"),
        quote="X causes Y",
        verdict="verified",
        origin="store",
        requirement_dispute=flag,
    )


def _disputed_state(*, required: bool = False, attempts: int = 0) -> KleaAgentState:
    """Build a one-step state whose claim record disputes the requirement."""
    state = _state()
    state.step_evidence = {
        1: StepEvidenceRecord(required=required, domain="papers", attempts=attempts)
    }
    state.claim_verification = {1: [_dispute_record("still needs a document")]}
    return state


def test_a_dispute_forces_a_lookup_for_an_exempt_step() -> None:
    """A flagged exempt step looks up, falling back to the step summary."""
    lookup = _RecordingLookup(hits=[{"file_name": "b.md", "headings": ["Results"]}])
    node = _agent_node(lookup=lookup)
    state = _disputed_state(required=False)

    update = node.retrieve(
        state,
        _decision(node, _step(1, evidence_required=False, domain="papers", query="")),
    )

    # The step summary stands in for the query the round did not ask for.
    assert lookup.calls == [
        {"query": "Retrieve supporting evidence for step 1", "domain": "papers"}
    ]
    record = update["step_evidence"][1]
    assert record.required is True
    assert record.attempts == 0
    assert record.evidence[0].file_name == "b.md"
    # The consumed flag is blanked; the verdict and provenance survive.
    cleared = update["claim_verification"][1][0]
    assert cleared.requirement_dispute == ""
    assert cleared.verdict == "verified"
    assert cleared.quote == "X causes Y"
    assert cleared.origin == "store"


def test_a_verifier_audit_dispute_reaches_the_retriever() -> None:
    """The verifier's audit-driven dispute is the flag the retriever flips."""
    import logging
    from typing import cast

    from klea_agent.nodes.verifying_claims import (
        ClaimVerificationSchema,
        RequirementAudit,
        VerifyingClaims,
    )

    verifier = VerifyingClaims(
        logger=logging.getLogger("test"),
        label="Verifying claims",
        llm_models=cast(Any, {"chat": object()}),
    )
    state = _disputed_state(required=False)
    verified = state.model_copy(
        update=verifier._update_state(
            ClaimVerificationSchema(
                claims=[_dispute_record("")],
                requirement_audit=[
                    RequirementAudit(
                        step_number=1,
                        evidence_required=True,
                        reason="asserts a measured property",
                    )
                ],
            ),
            state,
            None,
        )
    )
    assert (
        verified.claim_verification[1][0].requirement_dispute
        == "asserts a measured property"
    )

    calls: list[tuple[str, str]] = []

    def lookup(*, query: str, domain: str) -> list[dict[str, Any]]:
        calls.append((domain, query))
        return []

    node = _agent_node(lookup=cast(Any, lookup))
    update = node.retrieve(
        verified,
        _decision(node, _step(1, evidence_required=False, domain="papers", query="")),
    )

    summary = next(
        step.summary for step in verified.plan.step_list if step.step_number == 1
    )
    assert calls == [("papers", summary)]
    assert update["step_evidence"][1].required is True
    assert update["step_evidence"][1].attempts == 1
    assert update["claim_verification"][1][0].requirement_dispute == ""


def test_a_dispute_exempts_a_required_step() -> None:
    """A flagged required step records an exemption and runs no lookup."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)
    state = _disputed_state(required=True)

    update = node.retrieve(
        state,
        _decision(node, _step(1, evidence_required=True, domain="papers", query="q")),
    )

    assert lookup.calls == []
    record = update["step_evidence"][1]
    assert record.required is False
    assert record.attempts == 0
    assert record.evidence == []
    assert update["claim_verification"][1][0].requirement_dispute == ""


def test_two_records_for_one_step_fold_the_dispute_and_are_both_blanked() -> None:
    """Only the second record is flagged, yet the step folds and both clear."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)
    state = _disputed_state(required=False)
    state.claim_verification = {
        1: [_dispute_record(""), _dispute_record("still needs a document")]
    }

    update = node.retrieve(
        state,
        _decision(node, _step(1, evidence_required=False, domain="papers", query="")),
    )

    assert lookup.calls == [
        {"query": "Retrieve supporting evidence for step 1", "domain": "papers"}
    ]
    cleared = update["claim_verification"][1]
    assert len(cleared) == 2
    assert all(record.requirement_dispute == "" for record in cleared)


def test_an_empty_dispute_leaves_the_claim_records_untouched() -> None:
    """A claim record with a blank flag never rewrites the map."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)
    state = _state()
    state.claim_verification = {1: [_dispute_record("")]}

    update = node.retrieve(
        state,
        _decision(node, _step(1, evidence_required=True, domain="papers", query="q")),
    )

    assert "claim_verification" not in update


def test_round_inspect_details_include_prompt_and_raw_output():
    """The round details include the prompt and raw output; pre-plan has none."""
    from klea_utils.nodes.context import LLMNodeContext
    from langchain_core.messages import AIMessage
    from langchain_core.prompt_values import StringPromptValue

    node = RetrievingEvidence(
        logger=LOGGER,
        label="Retrieving evidence",
        llm_models={"chat": object()},
        retriever_config=_catalogue(),
    )
    decision = {
        "decisions": [
            {
                "step_number": 1,
                "evidence_required": False,
                "domain": "books",
                "query": "",
                "reason": "no lookup was run",
            }
        ]
    }
    ctx = LLMNodeContext()
    ctx.prompt = StringPromptValue(text="the retriever prompt")
    ctx.output = AIMessage(content="the raw retriever output")

    payload = node._inspect_payload(_state(), decision, {}, ctx)
    details = payload.details or {}
    assert details["input_prompt"]
    assert "the raw retriever output" in details["unprocessed_output"]

    without_ctx = node._inspect_payload(_state(), decision, {})
    without_details = without_ctx.details or {}
    assert "input_prompt" not in without_details
    assert "unprocessed_output" not in without_details

    coverage = build_corpus_coverage(_catalogue())
    assert "input_prompt" not in coverage
    assert "unprocessed_output" not in coverage


def _decision(node: RetrievingEvidence, *steps: dict[str, Any]) -> Any:
    """Build a round decision (one item per listed step) for the node's schema."""
    schema: Any = node._get_output_schema(_state(), None)
    return schema(decisions=list(steps))


# ---------------------------------------------------------------------------
# Pre-plan corpus coverage (the deterministic, LLM-free branch)
# ---------------------------------------------------------------------------


def test_corpus_coverage_lists_every_catalogue_domain() -> None:
    """The pre-plan block describes every configured domain and its stores."""
    coverage = build_corpus_coverage(_catalogue())

    assert "### papers" in coverage
    assert "Description: Peer-reviewed papers" in coverage
    assert "### docs" in coverage
    assert "Description: Project documentation" in coverage
    assert "Vector stores: (none)" in coverage
    assert "BM25 stores: (none)" in coverage
    assert "Filter fields: (none)" in coverage
    assert coverage.index("### papers") < coverage.index("### docs")


def test_corpus_coverage_caps_one_domain_entry() -> None:
    """A single oversized domain entry is cut at the per-domain cap."""
    long_description = "x" * (CORPUS_COVERAGE_DOMAIN_MAX_CHARS + 500)
    config = RetrieverConfig(domains={"papers": {"description": long_description}})

    coverage = build_corpus_coverage(config)

    note = (
        "[truncated: domain entry capped at "
        f"{CORPUS_COVERAGE_DOMAIN_MAX_CHARS} characters]"
    )
    assert note in coverage
    first_block = coverage.split("\n[truncated", 1)[0]
    assert len(first_block) <= CORPUS_COVERAGE_DOMAIN_MAX_CHARS


def test_corpus_coverage_caps_the_total_budget() -> None:
    """Domains that exceed the total budget are omitted and counted."""
    description = "y" * 800
    domains = {f"domain-{index}": {"description": description} for index in range(6)}
    config = RetrieverConfig(domains=domains)

    coverage = build_corpus_coverage(config)

    assert coverage.count("### ") < 6
    assert "2 domain(s) omitted" in coverage
    assert f"({CORPUS_COVERAGE_TOTAL_MAX_CHARS} character budget)]" in coverage
    assert "### domain-0" in coverage
    assert "### domain-5" not in coverage


@pytest.mark.parametrize("config", [None, RetrieverConfig(domains={})])
def test_corpus_coverage_fails_closed_without_a_catalogue(config) -> None:
    """A missing or empty catalogue yields the fail-closed unknown text."""
    assert build_corpus_coverage(config) == CORPUS_COVERAGE_UNKNOWN


def test_corpus_coverage_fails_closed_when_rendering_raises(monkeypatch) -> None:
    """A rendering error yields the fail-closed unknown text."""

    def _boom(config):
        raise RuntimeError("catalogue exploded")

    monkeypatch.setattr("klea_agent.nodes.retrieving_evidence.render_catalogue", _boom)

    assert build_corpus_coverage(_catalogue()) == CORPUS_COVERAGE_UNKNOWN


def test_preplan_call_returns_only_the_corpus_coverage() -> None:
    """The pre-plan branch makes no LLM or lookup call."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = asyncio.run(node.execute(KleaAgentState()))

    assert update == {"corpus_coverage": build_corpus_coverage(_catalogue())}
    assert lookup.calls == []


# ---------------------------------------------------------------------------
# Evidence not required
# ---------------------------------------------------------------------------


def test_not_required_skips_lookup() -> None:
    """A step needing no evidence runs no lookup and keeps an exempt record."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(node, _step(1, evidence_required=False, domain="papers", query="")),
    )

    assert lookup.calls == []
    record = update["step_evidence"][1]
    assert record.required is False
    assert record.attempts == 0
    assert record.evidence == []


# ---------------------------------------------------------------------------
# Required: domain-confined lookup recorded as per-step evidence
# ---------------------------------------------------------------------------


def test_required_lookup_records_evidence() -> None:
    """One lookup with the chosen domain/query is recorded as evidence."""
    lookup = _RecordingLookup(
        hits=[
            {
                "file_name": "fig1.md",
                "headings": ["Methods", "Results"],
                "text": "the passage",
            }
        ]
    )
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(
            node,
            _step(
                1,
                evidence_required=True,
                domain="papers",
                query="neuron morphology",
            ),
        ),
    )

    assert lookup.calls == [{"query": "neuron morphology", "domain": "papers"}]

    records = update["step_evidence"][1].evidence
    assert len(records) == 1
    record = records[0]
    assert isinstance(record, StepEvidence)
    assert update["step_evidence"][1].required is True
    assert update["step_evidence"][1].attempts == 0
    assert record.query == "neuron morphology"
    assert record.domain == "papers"
    assert record.file_name == "fig1.md"
    assert list(record.headings) == ["Methods", "Results"]
    assert record.failed is False
    assert record.hits[0].file_name == "fig1.md"
    assert record.hits[0].text == "the passage"

    assert update["step_evidence"][1].domain == "papers"
    # A success keeps the attempt count at zero.
    assert update["step_evidence"][1].attempts == 0
    # The node never touches the per-claim verification outcome.
    assert "claim_verification" not in update


# ---------------------------------------------------------------------------
# Empty hits: a counted, recorded failure (never a pass)
# ---------------------------------------------------------------------------


def test_empty_hits_record_counted_failure() -> None:
    """No hits records ``failed=True`` and advances the attempt count to 1."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(
            node,
            _step(1, evidence_required=True, domain="docs", query="anything"),
        ),
    )

    assert len(lookup.calls) == 1
    record = update["step_evidence"][1].evidence[0]
    assert record.failed is True
    assert record.domain == "docs"
    assert update["step_evidence"][1].required is True
    assert update["step_evidence"][1].attempts == 1
    assert update["step_evidence"][1].domain == "docs"
    assert "claim_verification" not in update


# ---------------------------------------------------------------------------
# Cap of MAX_RETRIEVALS (2) exhausted: no lookup, count stays at the cap
# ---------------------------------------------------------------------------


def test_cap_exhaustion_skips_lookup() -> None:
    """Once the cap is reached no lookup runs and the step stays a failure."""
    assert MAX_RETRIEVALS == 2

    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(attempts={1: MAX_RETRIEVALS}),
        _decision(
            node, _step(1, evidence_required=True, domain="papers", query="retry")
        ),
    )

    assert lookup.calls == []
    record = update["step_evidence"][1].evidence[0]
    assert record.failed is True
    assert update["step_evidence"][1].attempts == MAX_RETRIEVALS
    assert update["plan"].status == "needs_input"


# ---------------------------------------------------------------------------
# RRF fusion of the vector and BM25 backends
# ---------------------------------------------------------------------------


def test_default_lookup_fuses_backends() -> None:
    """Both backends are queried and fused into bounded hits with text."""
    vector = _FakeManager(
        "vector",
        hits=[
            (_Doc("a.md", ["Intro"]), 0.9),
            (_Doc("b.md", ["Body"]), 0.8),
        ],
    )
    bm25 = _FakeManager(
        "bm25",
        hits=[
            (_Doc("b.md", ["Body"]), 12.0),
            (_Doc("c.md", ["End"]), 5.0),
        ],
    )
    node = _agent_node()
    node._stores = cast(Any, vector)
    node._bm25_stores = cast(Any, bm25)

    hits = node._default_lookup(query="morphology", domain="docs")

    assert vector.calls == [("docs", "morphology")]
    assert bm25.calls == [("docs", "morphology")]
    assert hits
    for hit in hits:
        assert set(hit) == {"file_name", "headings", "text"}
        assert isinstance(hit["headings"], list)
        assert hit["text"] == f"Content of {hit['file_name']}"
    assert {hit["file_name"] for hit in hits} == {"a.md", "b.md", "c.md"}


def test_default_lookup_caps_returned_hits() -> None:
    """At most ``MAX_EVIDENCE_HITS`` hits are returned."""
    vector = _FakeManager(
        "vector",
        hits=[
            (_Doc("a.md", ["Intro"]), 0.9),
            (_Doc("b.md", ["Intro"]), 0.8),
            (_Doc("c.md", ["Intro"]), 0.7),
            (_Doc("d.md", ["Intro"]), 0.6),
        ],
    )
    node = _agent_node()
    node._stores = cast(Any, vector)
    node._bm25_stores = cast(Any, None)

    hits = node._default_lookup(query="q", domain="docs")

    assert len(hits) == MAX_EVIDENCE_HITS == 3
    assert [hit["file_name"] for hit in hits] == ["a.md", "b.md", "c.md"]


def test_bounded_hit_text_collapses_whitespace_and_truncates() -> None:
    assert _bounded_hit_text("  a\t\nb\x00c  ") == "a b c"
    assert _bounded_hit_text("ＡＢＣ") == "ABC"
    too_long = "a" * (EVIDENCE_HIT_TEXT_MAX_CHARS + 10)
    clipped = _bounded_hit_text(too_long)
    marker = " [truncated]"
    assert len(clipped) <= EVIDENCE_HIT_TEXT_MAX_CHARS
    assert clipped == "a" * (EVIDENCE_HIT_TEXT_MAX_CHARS - len(marker)) + marker


# ---------------------------------------------------------------------------
# A single backend fault is swallowed; the other backend still returns
# ---------------------------------------------------------------------------


def test_backend_fault_is_swallowed() -> None:
    """A raising backend does not fail the lookup for the healthy backend."""
    failing = _FakeManager("vector", error=RuntimeError("backend down"))
    healthy = _FakeManager("bm25", hits=[(_Doc("ok.md", ["Results"]), 3.0)])
    node = _agent_node()
    node._stores = cast(Any, failing)
    node._bm25_stores = cast(Any, healthy)

    hits = node._default_lookup(query="q", domain="papers")

    assert failing.calls == [("papers", "q")]
    assert healthy.calls == [("papers", "q")]
    assert hits == [
        {
            "file_name": "ok.md",
            "headings": ["Results"],
            "text": "Content of ok.md",
        }
    ]


# ---------------------------------------------------------------------------
# The constrained domain schema can only choose configured domains
# ---------------------------------------------------------------------------


def test_domain_schema_rejects_unknown_domain() -> None:
    """The decision schema rejects a domain outside the configured catalogue."""
    node = _agent_node()
    schema: Any = node._get_output_schema(_state(), None)

    with pytest.raises(ValidationError):
        schema(
            decisions=[
                {
                    "step_number": 1,
                    "evidence_required": True,
                    "domain": "astrophysics",
                    "query": "not a configured domain",
                }
            ]
        )

    accepted = schema(
        decisions=[
            {
                "step_number": 1,
                "evidence_required": True,
                "domain": "papers",
                "query": "q",
            }
        ]
    )
    accepted_domain = getattr(accepted.decisions[0], "domain", None)
    assert getattr(accepted_domain, "value", accepted_domain) == "papers"


# ---------------------------------------------------------------------------
# The evidence-requirement reason (Phase 5 follow-up)
# ---------------------------------------------------------------------------


def test_decision_schema_defaults_reason_and_accepts_a_value() -> None:
    """The decision schema defaults ``reason`` to empty and accepts a value."""
    node = _agent_node()
    schema: Any = node._get_output_schema(_state(), None)

    omitted = schema(
        decisions=[
            {
                "step_number": 1,
                "evidence_required": True,
                "domain": "papers",
                "query": "q",
            }
        ]
    )
    assert getattr(omitted.decisions[0], "reason", None) == ""

    populated = schema(
        decisions=[
            _step(1, evidence_required=True, reason="reports a property"),
        ]
    )
    assert getattr(populated.decisions[0], "reason", None) == "reports a property"


def test_a_required_step_records_its_reason() -> None:
    """A required step's reason lands on its merged evidence record."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(
            node,
            _step(
                1,
                evidence_required=True,
                domain="papers",
                query="neuron morphology",
                reason="states a measured property",
            ),
        ),
    )

    assert update["step_evidence"][1].reason == "states a measured property"


def test_an_exempt_step_records_its_reason() -> None:
    """An exempt step keeps its reason and still runs no lookup."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(
            node,
            _step(
                1,
                evidence_required=False,
                domain="papers",
                reason="reshapes data the user supplied",
            ),
        ),
    )

    assert lookup.calls == []
    record = update["step_evidence"][1]
    assert record.required is False
    assert record.reason == "reshapes data the user supplied"
    assert record.evidence == []


def test_a_blank_reason_keeps_the_recorded_reason() -> None:
    """A later write with no reason does not erase the earlier one."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)
    state = _state()
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="papers", reason="earlier reason")
    }

    update = node.retrieve(
        state,
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="q", reason=""),
        ),
    )

    assert update["step_evidence"][1].reason == "earlier reason"


def test_a_disputed_step_records_the_dispute_reason() -> None:
    """The dispute's own reason explains the flipped requirement."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)
    state = _disputed_state(required=False)

    update = node.retrieve(
        state,
        _decision(
            node,
            _step(
                1,
                evidence_required=False,
                domain="papers",
                reason="the model thought it exempt",
            ),
        ),
    )

    assert update["step_evidence"][1].required is True
    assert update["step_evidence"][1].reason == "still needs a document"


def test_the_system_prompt_counts_computed_evidence_as_required() -> None:
    """The prompt treats a step computed from the collections as required."""
    prompt_path = (
        Path(__file__).resolve().parents[1]
        / "klea_agent"
        / "nodes"
        / "prompts"
        / "RetrievingEvidence_system.md"
    )
    text = prompt_path.read_text(encoding="utf-8")

    assert "## The reason" in text
    assert "computed, derived or aggregated from documents" in text


# ---------------------------------------------------------------------------
# The cannot-ground ask is raised in code once the cap is spent
# ---------------------------------------------------------------------------


def test_cap_spent_failure_raises_the_cannot_ground_ask() -> None:
    """Spending the cap blocks the step and sets the plan to needs_input."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(attempts={1: MAX_RETRIEVALS - 1}),
        _decision(node, _step(1, evidence_required=True, domain="docs", query="retry")),
    )

    assert update["step_evidence"][1].attempts == MAX_RETRIEVALS
    plan = update["plan"]
    assert plan.status == "needs_input"
    step = plan.step_list[0]
    assert step.status == "failed"
    assert step.needs_input == [CANNOT_GROUND_QUESTION]

    # The evidence record is still the counted failure, never a pass.
    assert update["step_evidence"][1].evidence[0].failed is True
    assert "claim_verification" not in update


def test_below_cap_failure_raises_no_ask() -> None:
    """A counted failure below the cap records no plan update."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(node, _step(1, evidence_required=True, domain="docs", query="retry")),
    )

    assert update["step_evidence"][1].attempts == 1
    assert "plan" not in update


def test_the_cap_spent_ask_fires_only_once() -> None:
    """The blocked step is no longer pending, so a later pass cannot re-ask."""
    node = _agent_node(lookup=_RecordingLookup(hits=[]))
    state = _state(attempts={1: MAX_RETRIEVALS - 1})
    decision = _decision(
        node, _step(1, evidence_required=True, domain="docs", query="retry")
    )

    first = node.retrieve(state, decision)
    assert "plan" in first

    state.plan = first["plan"]
    state.step_evidence = first["step_evidence"]
    second = node.retrieve(state, decision)
    assert "plan" not in second


# ---------------------------------------------------------------------------
# Phase 6: one decision call and one lookup per step of the round
# ---------------------------------------------------------------------------


def test_prompt_renders_every_step_of_the_round() -> None:
    """A two-step round renders both steps into the one decision prompt."""
    node = _agent_node()
    state = _state(step_numbers=(1, 2))

    variables = node._get_prompt_variables(state, None)

    assert "Step 1: Retrieve supporting evidence for step 1" in variables["step_block"]
    assert "Step 2: Retrieve supporting evidence for step 2" in variables["step_block"]
    assert "Success criteria: Evidence is located" in variables["step_block"]
    assert "papers" in variables["domains_block"]
    assert "docs" in variables["domains_block"]


def test_a_round_records_one_lookup_per_evidence_step() -> None:
    """Each evidence-requiring step gets its own confined lookup and record."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(step_numbers=(1, 2)),
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="neuron"),
            _step(2, evidence_required=True, domain="docs", query="config"),
        ),
    )

    assert lookup.calls == [
        {"query": "neuron", "domain": "papers"},
        {"query": "config", "domain": "docs"},
    ]
    assert sorted(update["step_evidence"]) == [1, 2]
    assert update["step_evidence"][1].evidence[0].domain == "papers"
    assert update["step_evidence"][2].evidence[0].domain == "docs"
    assert update["step_evidence"][1].domain == "papers"
    assert update["step_evidence"][2].domain == "docs"
    assert update["step_evidence"][1].attempts == 0
    assert update["step_evidence"][2].attempts == 0


def test_a_step_not_requiring_evidence_writes_an_exempt_record() -> None:
    """A step decided not to need evidence writes an exempt record."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(step_numbers=(1, 2)),
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="neuron"),
            _step(2, evidence_required=False, domain="docs", query=""),
        ),
    )

    assert lookup.calls == [{"query": "neuron", "domain": "papers"}]
    assert sorted(update["step_evidence"]) == [1, 2]
    assert update["step_evidence"][1].domain == "papers"
    # The not-required step keeps an exempt record: no lookup, no attempt.
    assert update["step_evidence"][2].required is False
    assert update["step_evidence"][2].attempts == 0
    assert update["step_evidence"][2].evidence == []


def test_a_cap_spent_on_one_step_blocks_only_that_step() -> None:
    """A step that spent its cap is blocked; its sibling is still retrieved."""
    lookup = _SelectiveLookup(
        {"papers": [{"file_name": "fig1.md", "headings": ["Methods"]}]}
    )
    node = _agent_node(lookup=lookup)
    state = _state(step_numbers=(1, 2), attempts={2: MAX_RETRIEVALS})

    update = node.retrieve(
        state,
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="found"),
            _step(2, evidence_required=True, domain="docs", query="spent"),
        ),
    )

    # The exhausted step runs no lookup; the sibling still does.
    assert [call["domain"] for call in lookup.calls] == ["papers"]
    assert update["step_evidence"][2].attempts == MAX_RETRIEVALS
    assert update["step_evidence"][1].evidence[0].failed is False
    assert update["step_evidence"][2].evidence[0].failed is True

    plan = update["plan"]
    assert plan.status == "needs_input"
    blocked = [step for step in plan.step_list if step.status == "failed"]
    assert [step.step_number for step in blocked] == [2]
    assert blocked[0].needs_input == [CANNOT_GROUND_QUESTION]
    pending = [step.step_number for step in plan.step_list if step.status == "pending"]
    assert pending == [1]


def test_a_failed_lookup_does_not_mask_a_successful_sibling() -> None:
    """One step's failure is recorded without losing its sibling's hit."""
    lookup = _SelectiveLookup(
        {"papers": [{"file_name": "fig1.md", "headings": ["Methods"]}]}
    )
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(step_numbers=(1, 2)),
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="found"),
            _step(2, evidence_required=True, domain="docs", query="missing"),
        ),
    )

    assert [call["domain"] for call in lookup.calls] == ["papers", "docs"]
    assert update["step_evidence"][1].evidence[0].failed is False
    assert update["step_evidence"][1].evidence[0].file_name == "fig1.md"
    assert update["step_evidence"][2].evidence[0].failed is True
    assert update["step_evidence"][2].attempts == 1
    assert update["step_evidence"][1].domain == "papers"
    assert update["step_evidence"][2].domain == "docs"
    assert "plan" not in update


def test_a_decision_for_an_unselected_step_is_ignored() -> None:
    """A decision for a step outside the round is dropped, not applied."""
    lookup = _RecordingLookup(hits=[{"file_name": "a.md", "headings": ["Intro"]}])
    node = _agent_node(lookup=lookup)
    state = _state(step_numbers=(1, 2, 3), done=(1,))

    update = node.retrieve(
        state,
        _decision(
            node,
            _step(1, evidence_required=True, domain="papers", query="resolved"),
            _step(2, evidence_required=True, domain="papers", query="live"),
        ),
    )

    assert lookup.calls == [{"query": "live", "domain": "papers"}]
    # Step 1 is outside the round's batch, so its decision is dropped and no
    # record is written for it.
    assert 1 not in update["step_evidence"]
    assert sorted(update["step_evidence"]) == [2]


def test_execute_decides_a_two_step_round_in_one_model_call(monkeypatch) -> None:
    """One invocation covers the whole round (one model call, one update)."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)
    calls: list[Any] = []

    async def fake_invoke(ctx: Any) -> dict[str, Any]:
        calls.append(ctx.prompt)
        schema: Any = node._get_output_schema(_state(), None)
        parsed = schema(
            decisions=[
                _step(1, evidence_required=True, domain="papers", query="first"),
                _step(2, evidence_required=True, domain="docs", query="second"),
            ]
        )
        return {
            "raw": AIMessage(content=json.dumps({"decisions": []})),
            "parsed": parsed,
            "parsing_error": None,
        }

    monkeypatch.setattr(node, "write_custom_stream", lambda event: None)
    monkeypatch.setattr(
        node, "_configure_llm", lambda ctx: (None, {"configurable": {}})
    )
    monkeypatch.setattr(node, "_invoke_llm", fake_invoke)

    update = asyncio.run(node.execute(_state(step_numbers=(1, 2))))

    assert len(calls) == 1
    prompt_text = calls[0].to_string()
    assert "Step 1: Retrieve supporting evidence for step 1" in prompt_text
    assert "Step 2: Retrieve supporting evidence for step 2" in prompt_text
    assert [call["domain"] for call in lookup.calls] == ["papers", "docs"]
    assert sorted(update["step_evidence"]) == [1, 2]
    assert update["step_evidence"][1].domain == "papers"
    assert update["step_evidence"][2].domain == "docs"
