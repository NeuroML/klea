#!/usr/bin/env python3
"""
Tests for the VerifyingClaims node and the claim-record validator (ADR-0065).

File: tests/test_verifying_claims.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from types import SimpleNamespace
from typing import Any, cast

from klea_agent.nodes.retrieving_evidence import MAX_RETRIEVALS
from klea_agent.nodes.verifying_claims import (
    CANNOT_GROUND_QUESTION,
    ClaimVerificationSchema,
    VerifyingClaims,
    claim_record_error,
)
from klea_agent.schemas import (
    ClaimVerification,
    EvaluationSchema,
    GoalSchema,
    KleaAgentState,
    PlanSchema,
    StepEvidence,
    StepSchema,
    StoreClaimSource,
)
from klea_utils.nodes.context import LLMNodeContext


def _node() -> VerifyingClaims:
    """Build the node with a placeholder model (no LLM is called in these tests)."""
    return VerifyingClaims(
        logger=logging.getLogger("test"),
        label="Verifying claims",
        llm_models=cast(Any, {"chat": object()}),
    )


def _state() -> KleaAgentState:
    """Build a checkpoint state with a two-step in-progress plan."""
    state = KleaAgentState(query="verify the claims")
    state.goal = GoalSchema(
        goal="verify the claims", success_criteria="claims verified"
    )
    state.plan = PlanSchema(
        step_list=[
            StepSchema(step_number=1, summary="retrieve the evidence"),
            StepSchema(step_number=2, summary="verify the claims"),
        ],
        status="in_progress",
    )
    return state


def _store_record(**overrides: Any) -> ClaimVerification:
    """Build a minimal admissible ``store`` claim record, with overrides."""
    values: dict[str, Any] = {
        "step_number": 2,
        "claim": "X causes Y",
        "origin": "store",
        "source": StoreClaimSource(
            domain="neuro",
            file_name="paper.md",
            headings=["Results", "Mechanism"],
        ),
        "quote": "X causes Y (Results).",
    }
    values.update(overrides)
    return ClaimVerification(**values)


def _user_record(**overrides: Any) -> ClaimVerification:
    """Build a minimal admissible ``user_supplied`` claim record, with overrides."""
    values: dict[str, Any] = {
        "step_number": 2,
        "claim": "the user states Z",
        "origin": "user_supplied",
        "user_attribution": "user turn 2",
    }
    values.update(overrides)
    return ClaimVerification(**values)


def _prior_record(**overrides: Any) -> ClaimVerification:
    """Build a minimal admissible ``prior_work`` claim record, with overrides."""
    values: dict[str, Any] = {
        "step_number": 2,
        "claim": "step 1 produced the data",
        "origin": "prior_work",
        "cited_step": 1,
    }
    values.update(overrides)
    return ClaimVerification(**values)


# --- Common rules -----------------------------------------------------


def test_a_zero_step_number_is_rejected():
    error = claim_record_error(_store_record(step_number=0))
    assert error == "step_number must be a positive plan-step number"


def test_an_empty_claim_is_rejected():
    error = claim_record_error(_store_record(claim="   "))
    assert error == "the claim must not be empty"


def test_an_unverified_claim_requires_a_reason():
    error = claim_record_error(_store_record(verdict="unverified"))
    assert error == "an unverified claim must carry a reason"


def test_an_unverified_claim_with_a_reason_is_admissible():
    record = _store_record(verdict="unverified", reason="the quote is ambiguous")
    assert claim_record_error(record) is None


def test_an_empty_verdict_is_exempt_from_the_reason_rule():
    """``""`` means "not yet checked", so it carries no reason."""
    assert claim_record_error(_store_record(verdict="")) is None


# --- store origin -----------------------------------------------------


def test_a_store_record_is_admissible():
    assert claim_record_error(_store_record()) is None


def test_a_store_record_may_verify():
    """``store`` is the only origin that may reach ``verified``."""
    assert claim_record_error(_store_record(verdict="verified")) is None


def test_a_store_record_without_a_locator_is_rejected():
    error = claim_record_error(_store_record(source=None))
    assert error == "a store claim must carry a StoreClaimSource locator"


def test_a_store_record_without_a_domain_is_rejected():
    source = StoreClaimSource(domain="", file_name="paper.md", headings=["Results"])
    error = claim_record_error(_store_record(source=source))
    assert error == "a store claim's source.domain must not be empty"


def test_a_store_record_without_a_file_name_is_rejected():
    source = StoreClaimSource(domain="neuro", file_name="", headings=["Results"])
    error = claim_record_error(_store_record(source=source))
    assert error == "a store claim's source.file_name must not be empty"


def test_a_store_record_without_headings_is_admissible():
    """``headings`` are best-effort: an empty list is accepted."""
    source = StoreClaimSource(domain="neuro", file_name="paper.md", headings=[])
    record = _store_record(source=source, verdict="verified")
    assert claim_record_error(record) is None


def test_a_store_record_with_a_blank_heading_is_admissible():
    """``headings`` are best-effort: blank entries do not reject the record."""
    source = StoreClaimSource(
        domain="neuro", file_name="paper.md", headings=["Results", "  "]
    )
    assert claim_record_error(_store_record(source=source)) is None


def test_a_store_record_without_a_quote_is_rejected():
    error = claim_record_error(_store_record(quote="   "))
    assert error == "a store claim must carry a non-empty supporting quote"


def test_a_store_record_whose_domain_differs_is_rejected():
    error = claim_record_error(_store_record(), expected_domain="other")
    assert error == (
        "a store claim's source.domain must be the step's retrieval domain "
        "(other), not (neuro)"
    )


def test_a_store_record_matching_the_expected_domain_is_admissible():
    assert claim_record_error(_store_record(), expected_domain="neuro") is None


# --- user_supplied origin ---------------------------------------------


def test_a_user_supplied_record_is_admissible():
    assert claim_record_error(_user_record()) is None


def test_a_user_supplied_record_may_be_unverified_with_a_reason():
    record = _user_record(verdict="unverified", reason="not ingested into a domain")
    assert claim_record_error(record) is None


def test_a_user_supplied_record_with_a_locator_is_rejected():
    record = _user_record(
        source=StoreClaimSource(domain="neuro", file_name="paper.md", headings=["R"])
    )
    error = claim_record_error(record)
    assert error == "a user-supplied claim must not carry a StoreClaimSource"


def test_a_user_supplied_record_without_attribution_is_rejected():
    error = claim_record_error(_user_record(user_attribution="  "))
    assert error == "a user-supplied claim must name its user attribution"


def test_a_user_supplied_record_never_verifies():
    error = claim_record_error(_user_record(verdict="verified"))
    assert error == "a user-supplied claim is attributed, never verified"


# --- prior_work origin ------------------------------------------------


def test_a_prior_work_record_is_admissible():
    assert claim_record_error(_prior_record()) is None


def test_a_prior_work_record_with_a_locator_is_rejected():
    record = _prior_record(
        source=StoreClaimSource(domain="neuro", file_name="paper.md", headings=["R"])
    )
    error = claim_record_error(record)
    assert error == "a prior-work claim must not carry a StoreClaimSource"


def test_a_prior_work_record_without_a_cited_step_is_rejected():
    error = claim_record_error(_prior_record(cited_step=0))
    assert error == "a prior-work claim must cite a positive earlier plan step"


def test_a_prior_work_record_leaves_the_verdict_empty():
    error = claim_record_error(_prior_record(verdict="unverified", reason="n/a"))
    assert error == "a prior-work claim's verdict is left to Evaluating; keep it empty"


# --- _update_state: sole writer / merge / fail-closed -----------------


def test_update_state_writes_only_the_claim_verification_key():
    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_record(verdict="verified")]),
        _state(),
        LLMNodeContext(),
    )
    assert set(update) == {"claim_verification"}
    records = update["claim_verification"][2]
    assert len(records) == 1
    assert records[0].verdict == "verified"


def test_update_state_preserves_other_steps_records():
    """Replacing one step's records must leave sibling step keys intact."""
    state = _state()
    state.claim_verification = {
        1: [_store_record(step_number=1, claim="earlier", verdict="verified")]
    }
    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_record(step_number=2)]),
        state,
        LLMNodeContext(),
    )
    records = update["claim_verification"]
    assert sorted(records) == [1, 2]
    assert records[1][0].claim == "earlier"
    assert records[1][0].verdict == "verified"
    assert records[2][0].claim == "X causes Y"


def test_update_state_replaces_a_steps_records():
    state = _state()
    state.claim_verification = {2: [_store_record(step_number=2, claim="old")]}
    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_record(step_number=2, claim="new")]),
        state,
        LLMNodeContext(),
    )
    assert [record.claim for record in update["claim_verification"][2]] == ["new"]


def test_update_state_with_no_claims_keeps_existing_records():
    state = _state()
    state.claim_verification = {1: [_store_record(step_number=1)]}
    update = _node()._update_state(ClaimVerificationSchema(), state, LLMNodeContext())
    assert set(update) == {"claim_verification"}
    assert sorted(update["claim_verification"]) == [1]


def test_update_state_fails_closed_on_an_invalid_record():
    """An inadmissible record ends ``unverified`` with the rule it broke."""
    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_record(source=None)]),
        _state(),
        LLMNodeContext(),
    )
    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.reason == "a store claim must carry a StoreClaimSource locator"
    assert record.claim == "X causes Y"


# --- _get_prompt_variables: conditional sections ----------------------


def _prompt_state(*, evidence=None, outputs=None, domain=None):
    """Build a duck-typed state for ``_get_prompt_variables`` (prompt only).

    The hook reads only ``plan.step_list``, ``evidence``, ``step_outputs`` and
    ``evidence_domain``, so this small stand-in exercises the conditional
    section rendering without building a full checkpoint state.
    """
    step = SimpleNamespace(
        step_number=1,
        summary="retrieve the evidence",
        success_criteria="evidence retrieved",
        kind="tool",
        status="pending",
    )
    return SimpleNamespace(
        plan=SimpleNamespace(step_list=[step]),
        evidence=evidence or {},
        step_outputs=outputs or {},
        evidence_domain=domain,
    )


def test_prompt_omits_the_conditional_sections_when_there_is_nothing_to_show():
    """An absent block renders as the empty string, not a bare heading."""
    variables = _node()._get_prompt_variables(
        cast(Any, _prompt_state()), LLMNodeContext()
    )

    assert variables["evidence_block"] == ""
    assert variables["step_output_block"] == ""
    assert variables["domain_line"] == "(none)"
    assert "## Retrieved evidence" not in variables["evidence_block"]
    assert "## Step output" not in variables["step_output_block"]
    assert variables["step_block"] == (
        "Step 1: retrieve the evidence\n"
        "Success criteria: evidence retrieved\n"
        "Kind: tool"
    )


def test_prompt_renders_the_conditional_sections_when_they_are_populated():
    """A populated block carries its heading, a blank line and the body."""
    record = SimpleNamespace(
        domain="neuro",
        file_name="paper.md",
        headings=["Results", "Mechanism"],
        failed=False,
    )
    output = SimpleNamespace(render=lambda: "Found that X causes Y.")
    state = _prompt_state(
        evidence={1: [record]}, outputs={1: [output]}, domain={1: "neuro"}
    )

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["evidence_block"] == (
        "## Retrieved evidence\n\nDomain: neuro\n- paper.md (Results / Mechanism)"
    )
    assert variables["step_output_block"] == (
        "## Step output\n\nFound that X causes Y."
    )
    assert variables["domain_line"] == "neuro"


def test_prompt_renders_each_conditional_section_independently():
    """Only the populated block gains a heading; the other stays empty."""
    output = SimpleNamespace(render=lambda: "Found that X causes Y.")
    state = _prompt_state(outputs={1: [output]})

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["evidence_block"] == ""
    assert variables["step_output_block"] == (
        "## Step output\n\nFound that X causes Y."
    )


def test_prompt_notes_a_failed_lookup_in_the_evidence_block():
    """A failed retrieval is stated in the body rather than dropped."""
    record = SimpleNamespace(domain="", file_name="", headings=[], failed=True)
    state = _prompt_state(evidence={1: [record]}, domain="neuro")

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["evidence_block"] == (
        "## Retrieved evidence\n\nThe lookup failed; no source was retrieved."
    )


# --- cannot-ground ask (deterministic, raised in code) ----------------


def _cap_spent_state(*, attempts: int = MAX_RETRIEVALS) -> KleaAgentState:
    """Build a state whose step 2 went through ``Retrieving evidence``."""
    state = _state()
    state.evidence = {
        2: [StepEvidence(query="X causes Y", domain="neuro", failed=True)]
    }
    state.evidence_attempts = {2: attempts}
    return state


def _unverified_claim() -> ClaimVerification:
    """Build an admissible ``store`` record judged ``unverified``."""
    return _store_record(
        verdict="unverified", reason="the quote does not support the claim"
    )


def _verify(state: KleaAgentState, *claims: ClaimVerification) -> dict[str, Any]:
    """Run ``_update_state`` with the given claim records."""
    return _node()._update_state(
        ClaimVerificationSchema(claims=list(claims)), state, LLMNodeContext()
    )


def test_a_cap_spent_unverified_step_raises_the_ask():
    """A cap-spent step gains its question and the plan becomes needs_input."""
    update = _verify(_cap_spent_state(), _unverified_claim())

    assert set(update) == {"claim_verification", "plan"}
    plan = update["plan"]
    assert plan.status == "needs_input"
    blocked = next(step for step in plan.step_list if step.step_number == 2)
    assert blocked.status == "failed"
    assert blocked.needs_input == [CANNOT_GROUND_QUESTION]

    # The record is present and explicit, never a missing record.
    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.reason == "the quote does not support the claim"


def test_the_ask_fires_only_once():
    """The blocked step is no longer pending, so a second pass asks nothing."""
    node = _node()
    state = _cap_spent_state()
    result = ClaimVerificationSchema(claims=[_unverified_claim()])

    first = node._update_state(result, state, LLMNodeContext())
    assert "plan" in first

    state.plan = first["plan"]
    state.claim_verification = first["claim_verification"]
    second = node._update_state(result, state, LLMNodeContext())

    assert "plan" not in second
    assert set(second) == {"claim_verification"}


def test_a_soft_unverified_claim_raises_no_ask():
    """Below the cap an unverified claim proceeds to Evaluating with no ask."""
    state = _cap_spent_state(attempts=MAX_RETRIEVALS - 1)

    update = _verify(state, _unverified_claim())

    assert set(update) == {"claim_verification"}
    assert state.plan.status == "in_progress"


def test_a_verified_claim_at_the_cap_raises_no_ask():
    """Only a claim that stays unverified blocks the plan."""
    update = _verify(_cap_spent_state(), _store_record(verdict="verified"))

    assert set(update) == {"claim_verification"}


def test_a_step_that_never_retrieved_raises_no_ask():
    """The ask needs a retrieval attempt record, not only an attempt count."""
    state = _state()
    state.evidence_attempts = {2: MAX_RETRIEVALS}

    update = _verify(state, _unverified_claim())

    assert set(update) == {"claim_verification"}


def test_evaluation_schema_gains_no_groundedness_field():
    """Per-claim detail stays in the records; the schema is unchanged."""
    assert not (
        {"groundedness", "coverage", "confidence"} & set(EvaluationSchema.model_fields)
    )
