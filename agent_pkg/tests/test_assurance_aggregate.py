#!/usr/bin/env python3
"""
Run-level assurance aggregate tests

Covers the two-valued aggregate behind ``Mode.assurance`` (ADR-0065 Phase
5): every evidence-requiring step verified, one unverified or blocked step,
no claim record at all, and the refusal / ``/mode`` path that must stay
``unverified``.

File: tests/test_assurance_aggregate.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from typing import Literal

import pytest
from klea_agent.nodes.answer_user import AnswerUser
from klea_agent.nodes.verifying_claims import assurance_from_run
from klea_agent.schemas import (
    ClaimVerification,
    KleaAgentState,
    Mode,
    StepEvidence,
    StepEvidenceRecord,
    StoreClaimSource,
)

logger = logging.getLogger(__name__)


def _store_record(
    step_number: int = 1,
    verdict: Literal["", "verified", "unverified"] = "verified",
) -> ClaimVerification:
    """Return a store-origin claim record for ``step_number``."""
    return ClaimVerification(
        step_number=step_number,
        claim=f"claim {step_number}",
        origin="store",
        source=StoreClaimSource(domain="docs", file_name="reference.md"),
        quote="the supporting excerpt",
        verdict=verdict,
        reason="" if verdict == "verified" else "the quote does not support it",
    )


def _user_record(step_number: int = 1) -> ClaimVerification:
    """Return a user-supplied (attributed, never verifiable) record."""
    return ClaimVerification(
        step_number=step_number,
        claim=f"claim {step_number}",
        origin="user_supplied",
        user_attribution="the user",
        verdict="unverified",
        reason="attributed to the user, not to a source",
    )


def _prior_work_record(step_number: int = 2) -> ClaimVerification:
    """Return a prior-work record, whose verdict is left to ``Evaluating``."""
    return ClaimVerification(
        step_number=step_number,
        claim=f"claim {step_number}",
        origin="prior_work",
        cited_step=1,
        verdict="",
    )


def _evidence(*, failed: bool = False) -> StepEvidenceRecord:
    """Return the minimal evidence entry the aggregate inspects (``failed``).

    The aggregate reads only ``failed`` off a step's evidence entries, so the
    other locator fields stay at their defaults and these unit tests stay
    focused on the aggregate rather than on the retrieval record's full shape.
    """
    return StepEvidenceRecord(
        required=True,
        domain="docs",
        evidence=[StepEvidence(domain="docs", file_name="reference.md", failed=failed)],
    )


def _state(mode: Mode | None = None) -> KleaAgentState:
    """Return a scientific-mode state with an answer ready to deliver."""
    return KleaAgentState(
        query="q",
        message_for_user="answer",
        mode=mode or Mode(requested="scientific", resolved="scientific"),
    )


def test_a_fully_verified_run_produces_a_verified_assurance():
    """Every evidence-requiring step verified -> ``verified``."""
    state = _state()
    state.step_evidence = {1: _evidence(), 2: _evidence()}
    state.claim_verification = {
        1: [_store_record(1), _user_record(1)],
        2: [_store_record(2), _prior_work_record(2)],
    }

    assert assurance_from_run(state) == "verified"


def test_one_unverified_step_produces_an_unverified_assurance():
    """One soft ``unverified`` step -> ``unverified``."""
    state = _state()
    state.step_evidence = {1: _evidence(), 2: _evidence()}
    state.claim_verification = {
        1: [_store_record(1)],
        2: [_store_record(2, verdict="unverified")],
    }

    assert assurance_from_run(state) == "unverified"


def test_a_failed_only_evidence_step_produces_an_unverified_assurance():
    """A failed-only evidence lookup -> ``unverified``, never a pass."""
    state = _state()
    state.step_evidence = {1: _evidence(failed=True)}
    state.claim_verification = {1: [_store_record(1)]}

    assert assurance_from_run(state) == "unverified"


def test_a_step_with_evidence_but_no_record_produces_an_unverified_assurance():
    """A missing record is never a success -> ``unverified``."""
    state = _state()
    state.step_evidence = {1: _evidence(), 2: _evidence()}
    state.claim_verification = {1: [_store_record(1)]}

    assert assurance_from_run(state) == "unverified"


def test_a_run_with_no_claim_records_produces_an_unverified_assurance():
    """No claim record at all -> ``unverified``."""
    state = _state()
    state.step_evidence = {1: _evidence()}

    assert assurance_from_run(state) == "unverified"


def test_a_general_mode_refusal_finds_an_unverified_assurance():
    """The refusal and ``/mode`` downgrade paths stay ``unverified``."""
    refused = Mode(
        requested="scientific",
        resolved="general",
        assurance="unverified",
        note="A general-mode session cannot be upgraded to scientific.",
        general_locked=True,
    )
    state = _state(mode=refused)
    state.step_evidence = {1: _evidence()}
    state.claim_verification = {1: [_store_record(1)]}

    assert assurance_from_run(state) == "unverified"


@pytest.mark.asyncio
async def test_answer_user_writes_verified_assurance_for_a_fully_verified_run(
    monkeypatch,
):
    """The delivery node writes ``verified`` onto ``mode`` for a verified run."""
    node = AnswerUser(logging.getLogger("test"), "Preparing response")
    monkeypatch.setattr(node, "write_custom_stream", lambda event: None)
    state = _state()
    state.step_evidence = {1: _evidence()}
    state.claim_verification = {1: [_store_record(1)]}

    update = await node.execute(state)

    assert update["mode"].assurance == "verified"
    assert update["mode"].requested == "scientific"
    assert update["mode"].resolved == "scientific"


@pytest.mark.asyncio
async def test_answer_user_keeps_unverified_assurance_with_no_records(
    monkeypatch,
):
    """With no claim record the checkpointed ``unverified`` label is kept."""
    node = AnswerUser(logging.getLogger("test"), "Preparing response")
    monkeypatch.setattr(node, "write_custom_stream", lambda event: None)
    state = _state()

    update = await node.execute(state)

    assert "mode" not in update


def test_an_exempt_step_without_a_claim_record_keeps_the_run_verified():
    """An explicit ``required=False`` step is exempt from the document check."""
    state = _state()
    state.step_evidence = {1: _evidence(), 2: StepEvidenceRecord(required=False)}
    state.claim_verification = {1: [_store_record(1)]}

    assert assurance_from_run(state) == "verified"


def test_a_step_with_no_evidence_record_fails_closed():
    """A plan step with no ``step_evidence`` record is read as required."""
    state = _state()
    state.step_evidence = {1: _evidence()}
    state.claim_verification = {
        1: [_store_record(1)],
        2: [_store_record(2, verdict="unverified")],
    }

    assert assurance_from_run(state) == "unverified"
