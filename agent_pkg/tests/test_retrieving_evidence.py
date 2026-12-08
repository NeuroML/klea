"""Tests for the ``Retrieving evidence`` node (ADR-0065).

These tests are fully self-contained: the node is constructed with a fabricated
stores-catalogue configuration and an injected deterministic lookup, so no LLM,
network or real retriever store is ever touched.

File: tests/test_retrieving_evidence.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from typing import Any, cast

import pytest
from klea_agent.nodes.retrieving_evidence import MAX_RETRIEVALS, RetrievingEvidence
from klea_agent.nodes.verifying_claims import CANNOT_GROUND_QUESTION
from klea_agent.schemas import StepEvidence
from klea_utils.stores.config import RetrieverConfig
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
    step_number: int = 1,
    status: str = "pending",
    attempts: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Build a minimal graph state with one pending plan step."""
    state: dict[str, Any] = {
        "plan": {
            "step_list": [
                {
                    "step_number": step_number,
                    "status": status,
                    "summary": "Retrieve supporting evidence",
                    "success_criteria": "Evidence is located",
                }
            ]
        }
    }
    if attempts is not None:
        state["evidence_attempts"] = dict(attempts)
    return state


def _decision(node: RetrievingEvidence, **kwargs: Any) -> Any:
    """Build a constrained decision object for the node's own schema."""
    schema: Any = node._get_output_schema(_state(), None)
    return schema(**kwargs)


# ---------------------------------------------------------------------------
# (1) Evidence not required
# ---------------------------------------------------------------------------


def test_not_required_skips_lookup() -> None:
    """A step needing no evidence yields no update and no lookup."""
    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(node, evidence_required=False, domain="papers", query=""),
    )

    assert update == {}
    assert lookup.calls == []


# ---------------------------------------------------------------------------
# (2) Required: domain-confined lookup recorded as per-step evidence
# ---------------------------------------------------------------------------


def test_required_lookup_records_evidence() -> None:
    """One lookup with the chosen domain/query is recorded as evidence."""
    lookup = _RecordingLookup(
        hits=[{"file_name": "fig1.md", "headings": ["Methods", "Results"]}]
    )
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(
            node,
            evidence_required=True,
            domain="papers",
            query="neuron morphology",
        ),
    )

    assert lookup.calls == [{"query": "neuron morphology", "domain": "papers"}]

    records = update["evidence"][1]
    assert len(records) == 1
    record = records[0]
    assert isinstance(record, StepEvidence)
    assert record.query == "neuron morphology"
    assert record.domain == "papers"
    assert record.file_name == "fig1.md"
    assert list(record.headings) == ["Methods", "Results"]
    assert record.failed is False

    assert update["evidence_domain"] == {1: "papers"}
    # A success records no attempt count.
    assert "evidence_attempts" not in update
    # The node never touches the per-claim verification outcome.
    assert "claim_verification" not in update


# ---------------------------------------------------------------------------
# (3) Empty hits: a counted, recorded failure (never a pass)
# ---------------------------------------------------------------------------


def test_empty_hits_record_counted_failure() -> None:
    """No hits records ``failed=True`` and advances the attempt count to 1."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(node, evidence_required=True, domain="docs", query="anything"),
    )

    assert len(lookup.calls) == 1
    record = update["evidence"][1][0]
    assert record.failed is True
    assert record.domain == "docs"
    assert update["evidence_attempts"] == {1: 1}
    assert update["evidence_domain"] == {1: "docs"}
    assert "claim_verification" not in update


# ---------------------------------------------------------------------------
# (4) Cap of MAX_RETRIEVALS (2) exhausted: no lookup, count stays at the cap
# ---------------------------------------------------------------------------


def test_cap_exhaustion_skips_lookup() -> None:
    """Once the cap is reached no lookup runs and the step stays a failure."""
    assert MAX_RETRIEVALS == 2

    lookup = _RecordingLookup()
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(attempts={1: MAX_RETRIEVALS}),
        _decision(node, evidence_required=True, domain="papers", query="retry"),
    )

    assert lookup.calls == []
    record = update["evidence"][1][0]
    assert record.failed is True
    assert update["evidence_attempts"] == {1: MAX_RETRIEVALS}


# ---------------------------------------------------------------------------
# (5) RRF fusion of the vector and BM25 backends
# ---------------------------------------------------------------------------


def test_default_lookup_fuses_backends() -> None:
    """Both backends are queried and fused into ``{file_name, headings}`` hits."""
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
        assert set(hit) == {"file_name", "headings"}
        assert isinstance(hit["headings"], list)
    assert {hit["file_name"] for hit in hits} == {"a.md", "b.md", "c.md"}


# ---------------------------------------------------------------------------
# (6) A single backend fault is swallowed; the other backend still returns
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
    assert hits == [{"file_name": "ok.md", "headings": ["Results"]}]


# ---------------------------------------------------------------------------
# The constrained domain schema can only choose configured domains
# ---------------------------------------------------------------------------


def test_domain_schema_rejects_unknown_domain() -> None:
    """The decision schema rejects a domain outside the configured catalogue."""
    node = _agent_node()
    schema: Any = node._get_output_schema(_state(), None)

    with pytest.raises(ValidationError):
        schema(
            evidence_required=True,
            domain="astrophysics",
            query="not a configured domain",
        )

    accepted = schema(evidence_required=True, domain="papers", query="q")
    accepted_domain = getattr(accepted, "domain", None)
    assert getattr(accepted_domain, "value", accepted_domain) == "papers"


# ---------------------------------------------------------------------------
# (7) The cannot-ground ask is raised in code once the cap is spent
# ---------------------------------------------------------------------------


def test_cap_spent_failure_raises_the_cannot_ground_ask() -> None:
    """Spending the cap blocks the step and sets ``plan.status`` to needs_input."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(attempts={1: MAX_RETRIEVALS - 1}),
        _decision(node, evidence_required=True, domain="docs", query="retry"),
    )

    assert update["evidence_attempts"] == {1: MAX_RETRIEVALS}
    plan = update["plan"]
    assert plan["status"] == "needs_input"
    step = plan["step_list"][0]
    assert step["status"] == "failed"
    assert step["needs_input"] == [CANNOT_GROUND_QUESTION]

    # The evidence record is still the counted failure, never a pass.
    assert update["evidence"][1][0].failed is True
    assert "claim_verification" not in update


def test_below_cap_failure_raises_no_ask() -> None:
    """A counted failure below the cap records no plan update."""
    lookup = _RecordingLookup(hits=[])
    node = _agent_node(lookup=lookup)

    update = node.retrieve(
        _state(),
        _decision(node, evidence_required=True, domain="docs", query="retry"),
    )

    assert update["evidence_attempts"] == {1: 1}
    assert "plan" not in update


def test_the_cap_spent_ask_fires_only_once() -> None:
    """The blocked step is no longer pending, so a later pass cannot re-ask."""
    node = _agent_node(lookup=_RecordingLookup(hits=[]))
    state = _state(attempts={1: MAX_RETRIEVALS - 1})
    decision = _decision(node, evidence_required=True, domain="docs", query="retry")

    first = node.retrieve(state, decision)
    assert "plan" in first

    state["plan"] = first["plan"]
    second = node.retrieve(state, decision)
    assert "plan" not in second
