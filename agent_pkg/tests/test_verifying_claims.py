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
    StepEvidenceRecord,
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


def test_inspect_details_include_prompt_output_and_audit():
    """The round inspect details include the prompt, raw output and audit."""
    from klea_agent.nodes.verifying_claims import RequirementAudit
    from klea_utils.nodes.context import LLMNodeContext
    from langchain_core.messages import AIMessage
    from langchain_core.prompt_values import StringPromptValue

    node = _node()
    ctx = LLMNodeContext()
    ctx.prompt = StringPromptValue(text="the verifier prompt")
    ctx.output = AIMessage(content="the raw verifier output")
    result = ClaimVerificationSchema(
        requirement_audit=[
            RequirementAudit(
                step_number=1,
                evidence_required=True,
                reason="needs a source",
            )
        ]
    )

    payload = node._inspect_payload(_state(), {}, [], {}, ctx, result)

    details = payload.details or {}
    assert details["input_prompt"]
    assert "the raw verifier output" in details["unprocessed_output"]
    assert details["requirement_audit"] == [
        {
            "step_number": 1,
            "evidence_required": True,
            "reason": "needs a source",
        }
    ]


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
    # The earlier record survives untouched, and the step the round selected --
    # which the empty result said nothing about -- still ends with one explicit
    # fail-closed record instead of a missing one.
    assert update["claim_verification"][1] == state.claim_verification[1]
    for number in set(update["claim_verification"]) - {1}:
        records = update["claim_verification"][number]
        assert [record.verdict for record in records] == ["unverified"]


# --- Phase 6: batching the verifier over a multi-step round ----------------


def _batch_state(step_numbers, done=()):
    """Return a state whose plan frontier is every step not in *done*."""
    from klea_agent.schemas import KleaAgentState, Mode, PlanSchema, StepSchema

    steps = [
        StepSchema(
            step_number=number,
            summary=f"work for step {number}",
            kind="tool",
            status="done" if number in done else "pending",
        )
        for number in step_numbers
    ]
    return KleaAgentState(
        mode=Mode(requested="scientific", resolved="scientific"),
        plan=PlanSchema(status="in_progress", step_list=steps),
    )


def _store_claim(step_number, domain="docs", verdict="verified"):
    """Return a store-origin claim record for *step_number*."""
    from klea_agent.schemas import ClaimVerification, StoreClaimSource

    return ClaimVerification(
        step_number=step_number,
        claim=f"claim for step {step_number}",
        origin="store",
        source=StoreClaimSource(domain=domain, file_name="reference.md"),
        quote="the supporting excerpt",
        verdict=verdict,
        reason="" if verdict == "verified" else "the quote does not support it",
    )


def test_prompt_variables_render_every_step_of_the_round():
    """A two-step round renders both steps, both domains and both outputs."""
    from klea_agent.schemas import StepEvidence, StepOutput

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="a.md")],
        ),
        2: StepEvidenceRecord(required=True, domain="code"),
    }
    state.step_outputs = {2: [StepOutput(result="the step said this")]}

    variables = _node()._get_prompt_variables(state, None)

    assert "### Step 1" in variables["step_block"]
    assert "### Step 2" in variables["step_block"]
    assert "work for step 1" in variables["step_block"]
    assert "work for step 2" in variables["step_block"]
    assert "- a.md" in variables["evidence_block"]
    assert "the step said this" in variables["step_output_block"]
    assert "Step 1: docs" in variables["domain_line"]
    assert "Step 2: code" in variables["domain_line"]


def test_prompt_variables_render_hit_text_in_evidence_block():
    from klea_agent.schemas import StepEvidence, StepEvidenceHit

    state = _batch_state([1])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[
                StepEvidence(
                    query="q",
                    domain="docs",
                    file_name="a.md",
                    headings=["Results", "Mechanism"],
                    hits=[
                        StepEvidenceHit(
                            file_name="a.md",
                            headings=["Results", "Mechanism"],
                            text="the passage",
                        )
                    ],
                )
            ],
        )
    }

    variables = _node()._get_prompt_variables(state, None)
    evidence_block = variables["evidence_block"]

    assert "- a.md (Results / Mechanism)" in evidence_block
    assert "  - Hit 1: file: a.md; headings: Results / Mechanism" in evidence_block
    assert "    Text: the passage" in evidence_block
    assert evidence_block.index("- a.md (Results / Mechanism)") < evidence_block.index(
        "  - Hit 1: file: a.md; headings: Results / Mechanism"
    )


def test_update_state_stores_records_for_every_step_of_the_round():
    """A two-step round ends with records for both steps, not only the first."""
    state = _batch_state([1, 2])

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1), _store_claim(2)]),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert sorted(records) == [1, 2]
    assert [record.verdict for record in records[1]] == ["verified"]
    assert [record.verdict for record in records[2]] == ["verified"]


def test_update_state_leaves_a_resolved_sibling_step_untouched():
    """A step outside the round keeps the records an earlier round stored."""
    state = _batch_state([1, 2, 3], done=(1,))
    earlier = _store_claim(1)
    state.claim_verification = {1: [earlier]}

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(2), _store_claim(3)]),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert records[1] == [earlier]
    assert sorted(records) == [1, 2, 3]


def test_a_fully_verified_two_step_round_yields_a_verified_assurance():
    """Batching closes the hole: every step of the round is judged and verifies."""
    from klea_agent.nodes.verifying_claims import assurance_from_run
    from klea_agent.schemas import StepEvidence

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="a.md")],
        ),
        2: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="b.md")],
        ),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1), _store_claim(2)]),
        state,
        LLMNodeContext(),
    )
    state.claim_verification = update["claim_verification"]

    assert assurance_from_run(state) == "verified"


def test_a_mixed_two_step_round_stays_unverified():
    """One unverified step of the round keeps the whole run unverified."""
    from klea_agent.nodes.verifying_claims import assurance_from_run
    from klea_agent.schemas import StepEvidence

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="a.md")],
        ),
        2: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="b.md")],
        ),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1), _store_claim(2, verdict="unverified")]
        ),
        state,
        LLMNodeContext(),
    )
    state.claim_verification = update["claim_verification"]

    assert assurance_from_run(state) == "unverified"


def test_a_failed_only_lookup_in_a_batched_round_stays_unverified():
    """A failed-only evidence step in the round is never a pass."""
    from klea_agent.nodes.verifying_claims import assurance_from_run
    from klea_agent.schemas import StepEvidence

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", failed=True)],
        ),
        2: StepEvidenceRecord(
            required=True,
            domain="docs",
            evidence=[StepEvidence(query="q", domain="docs", file_name="b.md")],
        ),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1), _store_claim(2)]),
        state,
        LLMNodeContext(),
    )
    state.claim_verification = update["claim_verification"]

    assert assurance_from_run(state) == "unverified"


def test_an_omitted_step_gets_a_fail_closed_record():
    """A selected step the model skipped still ends with an explicit record."""
    from klea_agent.nodes.verifying_claims import NO_CLAIM_REASON

    state = _batch_state([1, 2])

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1)]),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"][2]
    assert len(records) == 1
    assert records[0].verdict == "unverified"
    assert records[0].reason == NO_CLAIM_REASON


def test_an_omitted_cap_spent_step_raises_the_ask():
    """An unclaimed cap-spent step blocks the round and keeps its record."""
    from klea_agent.nodes.verifying_claims import NO_CLAIM_REASON
    from klea_agent.schemas import StepEvidence

    state = _batch_state([1, 2])
    state.step_evidence = {
        2: StepEvidenceRecord(
            required=True,
            domain="docs",
            attempts=MAX_RETRIEVALS,
            evidence=[StepEvidence(query="q", domain="docs", failed=True)],
        )
    }

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1)]),
        state,
        LLMNodeContext(),
    )

    # The fail-closed record is still written for the omitted step.
    records = update["claim_verification"][2]
    assert len(records) == 1
    assert records[0].verdict == "unverified"
    assert records[0].reason == NO_CLAIM_REASON

    # ... and now raises the combined ask instead of passing silently.
    assert set(update) == {"claim_verification", "plan"}
    plan = update["plan"]
    assert plan.status == "needs_input"
    blocked = next(step for step in plan.step_list if step.step_number == 2)
    assert blocked.status == "failed"
    assert blocked.needs_input == [CANNOT_GROUND_QUESTION]


def test_a_store_claim_from_another_steps_domain_is_rejected():
    """A store claim must repeat its own step's retrieval domain."""
    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=True, domain="code"),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1), _store_claim(2, domain="docs")]
        ),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert "code" in record.reason
    assert "docs" in record.reason


def test_a_record_for_an_unselected_step_is_ignored():
    """A stray record cannot overwrite a step outside the round."""
    state = _batch_state([1, 2, 3], done=(1,))
    earlier = _store_claim(1)
    state.claim_verification = {1: [earlier]}

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1, verdict="unverified"), _store_claim(2)]
        ),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert records[1] == [earlier]
    assert [record.verdict for record in records[2]] == ["verified"]


def test_two_cap_spent_steps_raise_one_combined_plan_ask():
    """Two blocked steps of one round produce a single needs_input plan update."""
    from klea_agent.schemas import StepEvidence

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(
            required=True,
            domain="docs",
            attempts=MAX_RETRIEVALS,
            evidence=[StepEvidence(query="q", domain="docs", failed=True)],
        ),
        2: StepEvidenceRecord(
            required=True,
            domain="docs",
            attempts=MAX_RETRIEVALS,
            evidence=[StepEvidence(query="q", domain="docs", failed=True)],
        ),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[
                _store_claim(1, verdict="unverified"),
                _store_claim(2, verdict="unverified"),
            ]
        ),
        state,
        LLMNodeContext(),
    )

    assert set(update) == {"claim_verification", "plan"}
    plan = update["plan"]
    assert plan.status == "needs_input"
    blocked = [step for step in plan.step_list if step.status == "failed"]
    assert [step.step_number for step in blocked] == [1, 2]
    assert all(step.needs_input for step in blocked)


def test_execute_verifies_a_two_step_round_in_one_model_call(monkeypatch):
    """One invocation covers the whole round (no per-step model call)."""
    import asyncio
    import json

    from langchain_core.messages import AIMessage

    state = _batch_state([1, 2])
    calls = []

    def fake_configure(ctx):
        return None, {"configurable": {}}

    async def fake_invoke(ctx):
        calls.append(ctx.prompt)
        return {
            "raw": AIMessage(content=json.dumps({"claims": []})),
            "parsed": ClaimVerificationSchema(
                claims=[_store_claim(1), _store_claim(2)]
            ),
            "parsing_error": None,
        }

    node = _node()
    monkeypatch.setattr(node, "write_custom_stream", lambda event: None)
    monkeypatch.setattr(node, "_configure_llm", fake_configure)
    monkeypatch.setattr(node, "_invoke_llm", fake_invoke)

    update = asyncio.run(node.execute(state))

    assert len(calls) == 1
    prompt_text = calls[0].to_string()
    assert "### Step 1" in prompt_text
    assert "### Step 2" in prompt_text
    assert sorted(update["claim_verification"]) == [1, 2]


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


def _prompt_state(
    *, evidence=None, outputs=None, domain=None, required=None, reason=None
):
    """Build a state whose plan is a real, one-step round for the hook.

    ``_get_prompt_variables`` selects the round through ``PlanSchema.next_batch``
    and reads only ``step_evidence`` and ``step_outputs``
    besides the plan, so this stand-in carries a real one-step plan -- step 1,
    still ``pending`` -- and leaves the rest duck-typed, without building a full
    checkpoint state.
    """
    from klea_agent.schemas import PlanSchema, StepSchema

    step = StepSchema(
        step_number=1,
        summary="retrieve the evidence",
        success_criteria="evidence retrieved",
        kind="tool",
        status="pending",
    )

    def _per_step(number: int, value: Any, default: Any) -> Any:
        """Resolve a dict-or-scalar override for one step number."""
        if isinstance(value, dict):
            return value.get(number, default)
        return default if value is None else value

    return SimpleNamespace(
        plan=PlanSchema(step_list=[step]),
        step_evidence={
            number: SimpleNamespace(
                required=bool(_per_step(number, required, True)),
                reason=str(_per_step(number, reason, "") or ""),
                domain=(
                    (domain or {}).get(number, "")
                    if isinstance(domain, dict)
                    else str(domain or "")
                ),
                evidence=entries,
            )
            for number, entries in (evidence or {}).items()
        },
        step_outputs=outputs or {},
    )


def test_prompt_omits_the_conditional_sections_when_no_step_is_selected():
    """With no step in the round the optional blocks render as ``""``."""
    state = _prompt_state()
    # A resolved step is no longer part of the round's batch.
    state.plan.step_list[0].status = "done"

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["step_block"] == "(no runnable step)"
    assert variables["evidence_block"] == ""
    assert variables["step_output_block"] == ""
    assert variables["domain_line"] == "(none)"
    assert "## Retrieved evidence" not in variables["evidence_block"]
    assert "## Step output" not in variables["step_output_block"]


def test_prompt_renders_the_conditional_sections_when_they_are_populated():
    """A populated block carries its heading, a blank line and the step body."""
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

    assert variables["step_block"] == (
        "### Step 1\n\nretrieve the evidence\n"
        "Success criteria: evidence retrieved\n"
        "Kind: tool"
    )
    assert variables["evidence_block"] == (
        "## Retrieved evidence\n\n"
        "### Step 1\nDomain: neuro\n- paper.md (Results / Mechanism)"
    )
    assert variables["step_output_block"] == (
        "## Step output\n\n### Step 1\nFound that X causes Y."
    )
    assert variables["domain_line"] == "Step 1: neuro"


def test_prompt_renders_each_conditional_section_independently():
    """Each block renders its own body; an empty one states so explicitly."""
    output = SimpleNamespace(render=lambda: "Found that X causes Y.")
    state = _prompt_state(outputs={1: [output]})

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["evidence_block"] == (
        "## Retrieved evidence\n\n### Step 1\nNo evidence was retrieved for this step."
    )
    assert variables["step_output_block"] == (
        "## Step output\n\n### Step 1\nFound that X causes Y."
    )


def test_prompt_notes_a_failed_lookup_in_the_evidence_block():
    """A failed retrieval is stated in the body rather than dropped."""
    record = SimpleNamespace(domain="", file_name="", headings=[], failed=True)
    state = _prompt_state(evidence={1: [record]}, domain="neuro")

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert variables["evidence_block"] == (
        "## Retrieved evidence\n\n"
        "### Step 1\nThe lookup failed; no source was retrieved."
    )
    assert variables["step_output_block"] == (
        "## Step output\n\n### Step 1\nNo output was recorded for this step."
    )
    assert variables["domain_line"] == "Step 1: neuro"


def test_prompt_renders_an_exempt_step_distinctly_from_a_gap():
    """A not-required step reads differently from a required step with no hits."""
    node = _node()

    exempt = _batch_state([1, 2])
    exempt.step_evidence = {
        1: StepEvidenceRecord(required=False),
        2: StepEvidenceRecord(required=False),
    }
    exempt.step_outputs = {}

    gap = _batch_state([1, 2])
    gap.step_evidence = {
        1: StepEvidenceRecord(required=True),
        2: StepEvidenceRecord(required=True),
    }
    gap.step_outputs = {}

    exempt_block = node._get_prompt_variables(exempt, None)["evidence_block"]
    gap_block = node._get_prompt_variables(gap, None)["evidence_block"]

    assert exempt_block != gap_block


# --- cannot-ground ask (deterministic, raised in code) ----------------


def _cap_spent_state(*, attempts: int = MAX_RETRIEVALS) -> KleaAgentState:
    """Build a state whose step 2 went through ``Retrieving evidence``."""
    state = _state()
    state.step_evidence = {
        2: StepEvidenceRecord(
            required=True,
            domain="neuro",
            attempts=attempts,
            evidence=[StepEvidence(query="X causes Y", domain="neuro", failed=True)],
        )
    }
    return state


def _unverified_claim() -> ClaimVerification:
    """Build an admissible ``store`` record judged ``unverified``."""
    return _store_record(
        verdict="unverified", reason="the quote does not support the claim"
    )


def test_a_model_supplied_requirement_dispute_survives_into_the_record():
    """A disputed requirement rides through on the stored claim record."""
    state = _batch_state([1, 2])
    claim = _store_claim(1)
    claim.requirement_dispute = "still needs a document"

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[claim, _store_claim(2)]),
        state,
        LLMNodeContext(),
    )

    stored = update["claim_verification"][1][0]
    assert stored.requirement_dispute == "still needs a document"
    assert stored.verdict == "verified"


def test_an_omitted_exempt_step_is_disputed_the_other_way():
    """An exempted step that supplied no claim gets a disputed record."""
    from klea_agent.nodes.verifying_claims import NO_CLAIM_DISPUTE

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1)]), state, LLMNodeContext()
    )

    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.requirement_dispute == NO_CLAIM_DISPUTE


def test_an_omitted_step_with_no_record_carries_no_dispute():
    """A recordless step is required, so its fail-closed record is undisputed."""
    state = _batch_state([1, 2])

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[_store_claim(1)]), state, LLMNodeContext()
    )

    assert update["claim_verification"][2][0].requirement_dispute == ""


def test_the_fail_closed_replacement_preserves_a_requirement_dispute():
    """An inadmissible record keeps the dispute flag it was returned with."""
    claim = _store_record(source=None)
    claim.requirement_dispute = "still needs a document"

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[claim]), _state(), LLMNodeContext()
    )

    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.requirement_dispute == "still needs a document"


def _routing_agent():
    """Build a bare agent exposing only the routing dependencies."""
    from klea_agent.klea_agent import KleaAgent

    agent = KleaAgent.__new__(KleaAgent)
    agent.logger = logging.getLogger("test")
    agent._retrieving_evidence_node = cast(
        Any, SimpleNamespace(label="Retrieving evidence")
    )
    agent._op_evaluator_node = cast(Any, SimpleNamespace(label="Evaluating"))
    return agent


def _disputed_round():
    """Build a two-step round whose step 1 disputes its recorded requirement."""
    state = _batch_state([1, 2])
    claim = _store_claim(1)
    claim.requirement_dispute = "still needs a document"
    state.claim_verification = {1: [claim], 2: [_store_claim(2)]}
    return state


def test_claims_router_returns_the_retriever_for_a_disputed_under_cap_round():
    """A disputed step with a re-retrieval left loops back to the retriever."""
    state = _disputed_round()
    state.step_evidence = {1: StepEvidenceRecord(required=False, attempts=0)}

    assert _routing_agent()._claims_router(state) == "Retrieving evidence"


def test_claims_router_falls_through_at_the_cap():
    """A disputed step that spent the cap goes on to Evaluating."""
    state = _disputed_round()
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, attempts=MAX_RETRIEVALS)
    }

    assert _routing_agent()._claims_router(state) == "Evaluating"


def test_claims_router_falls_through_without_a_dispute():
    """An undisputed round goes straight to Evaluating."""
    state = _batch_state([1, 2])
    state.claim_verification = {1: [_store_claim(1)], 2: [_store_claim(2)]}

    assert _routing_agent()._claims_router(state) == "Evaluating"


def test_claims_router_falls_through_when_the_plan_is_blocked():
    """A blocked plan must reach the input HITL, never loop back."""
    state = _disputed_round()
    state.plan.status = "needs_input"
    state.step_evidence = {1: StepEvidenceRecord(required=False, attempts=0)}

    assert _routing_agent()._claims_router(state) == "Evaluating"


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


def test_a_cap_spent_exempt_step_raises_no_ask():
    """A not-required record never blocks the run, even with its cap spent."""
    state = _state()
    state.step_evidence = {
        2: StepEvidenceRecord(
            required=False,
            domain="neuro",
            attempts=MAX_RETRIEVALS,
            evidence=[StepEvidence(query="q", domain="neuro", failed=True)],
        )
    }

    update = _verify(state, _unverified_claim())

    assert set(update) == {"claim_verification"}


def test_a_recordless_step_is_required_but_below_the_cap():
    """A step with no record stays required at zero attempts, so no ask fires."""
    update = _verify(_state(), _unverified_claim())

    assert set(update) == {"claim_verification"}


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


def test_an_exempt_record_raises_no_cannot_ground_ask():
    """A ``required=False`` step runs no lookup, so it never raises the ask."""
    state = _cap_spent_state(attempts=MAX_RETRIEVALS)
    state.step_evidence[2] = StepEvidenceRecord(
        required=False, domain="neuro", attempts=MAX_RETRIEVALS
    )

    update = _verify(state, _unverified_claim())

    assert set(update) == {"claim_verification"}


def test_prompt_variables_render_an_exempt_step_distinctly():
    """An exempt step renders as an exemption, not as missing evidence."""
    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False, domain="code"),
    }

    variables = _node()._get_prompt_variables(state, None)

    assert (
        "Evidence not required: no lookup was run for this step."
        in variables["evidence_block"]
    )
    assert "No evidence was retrieved for this step." in variables["evidence_block"]
    assert "Step 2: code" in variables["domain_line"]


def test_evaluation_schema_gains_no_groundedness_field():
    """Per-claim detail stays in the records; the schema is unchanged."""
    assert not (
        {"groundedness", "coverage", "confidence"} & set(EvaluationSchema.model_fields)
    )


def test_prompt_renders_the_recorded_requirement_reason():
    """The evidence block renders the recorded reason for an exempt step."""
    state = _prompt_state(
        evidence={1: []},
        required={1: False},
        reason={1: "reshapes data the user supplied"},
    )

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert (
        "Requirement reason: reshapes data the user supplied"
        in variables["evidence_block"]
    )


def test_prompt_renders_the_recorded_requirement_reason_for_a_required_step():
    """A required step renders its recorded reason beside its evidence."""
    record = SimpleNamespace(
        domain="neuro", file_name="paper.md", headings=[], failed=False
    )
    output = SimpleNamespace(render=lambda: "Found that X causes Y.")
    state = _prompt_state(
        evidence={1: [record]},
        outputs={1: [output]},
        domain={1: "neuro"},
        required={1: True},
        reason={1: "reports a measured property"},
    )

    variables = _node()._get_prompt_variables(cast(Any, state), LLMNodeContext())

    assert (
        "Requirement reason: reports a measured property" in variables["evidence_block"]
    )


def test_the_verifier_prompt_names_the_evidence_requirement_audit():
    """The system prompt states the evidence-requirement audit judgement."""
    from pathlib import Path

    prompt = (
        Path(__file__).resolve().parent.parent
        / "klea_agent"
        / "nodes"
        / "prompts"
        / "VerifyingClaims_system.md"
    )
    text = prompt.read_text(encoding="utf-8")

    assert "copied verbatim from the step output" not in text
    lowered = text.lower()
    assert "hit" in lowered or "passage text" in lowered

    assert "evidence-requirement audit" in text
    assert "You judge three things" in text
    assert "Accept the recorded exemption" in text


def test_an_agreed_exempt_step_stores_no_claim_record(monkeypatch):
    """An accepted exemption drops the step's claims and stores no record."""
    from klea_agent.nodes.verifying_claims import RequirementAudit

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False, reason="reshapes data"),
    }
    state.claim_verification = {2: [_store_claim(2, domain="code")]}
    notices: list[str] = []
    monkeypatch.setattr(
        VerifyingClaims,
        "_emit_notice",
        lambda self, text: notices.append(text),
        raising=False,
    )

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1), _store_claim(2, domain="mismatch")],
            requirement_audit=[
                RequirementAudit(step_number=1, evidence_required=True),
                RequirementAudit(
                    step_number=2,
                    evidence_required=False,
                    reason="reshapes data",
                ),
            ],
        ),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert sorted(records) == [1]
    assert [record.verdict for record in records[1]] == ["verified"]
    assert any("Step 2: no evidence required" in text for text in notices)


def test_an_agreed_exempt_step_synthesises_no_no_claim_record():
    """An accepted exemption writes no NO_CLAIM record and no dispute flag."""
    from klea_agent.nodes.verifying_claims import RequirementAudit

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[
                RequirementAudit(step_number=2, evidence_required=False)
            ],
        ),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert sorted(records) == [1]
    assert records[1][0].requirement_dispute == ""


def test_an_exempt_step_without_an_audit_entry_keeps_the_no_claim_dispute():
    """Silence from the audit keeps the fail-closed NO_CLAIM dispute."""
    from klea_agent.nodes.verifying_claims import NO_CLAIM_DISPUTE, RequirementAudit

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[RequirementAudit(step_number=1, evidence_required=True)],
        ),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.requirement_dispute == NO_CLAIM_DISPUTE


def test_an_audit_entry_for_a_required_step_leaves_its_records_unchanged():
    """A required step keeps its validated claim records and verdicts."""
    from klea_agent.nodes.verifying_claims import RequirementAudit

    state = _batch_state([1])
    state.step_evidence = {1: StepEvidenceRecord(required=True, domain="docs")}

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[RequirementAudit(step_number=1, evidence_required=True)],
        ),
        state,
        LLMNodeContext(),
    )

    records = update["claim_verification"]
    assert sorted(records) == [1]
    assert [record.verdict for record in records[1]] == ["verified"]
    assert records[1][0].requirement_dispute == ""


def test_an_agreed_exempt_step_leaves_a_verified_assurance_reachable():
    """The agreed-exempt step is skipped, so a verified round stays verified."""
    from klea_agent.nodes.verifying_claims import (
        RequirementAudit,
        assurance_from_run,
    )

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[
                RequirementAudit(step_number=2, evidence_required=False)
            ],
        ),
        state,
        LLMNodeContext(),
    )

    assert assurance_from_run(state.model_copy(update=update)) == "verified"


def test_an_audit_disputing_an_exemption_flags_the_step():
    """An audit concluding documents ARE required disputes a recorded exemption."""
    from klea_agent.nodes.verifying_claims import RequirementAudit

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1), _store_claim(2)],
            requirement_audit=[
                RequirementAudit(step_number=1, evidence_required=True),
                RequirementAudit(
                    step_number=2,
                    evidence_required=True,
                    reason="asserts a measured property",
                ),
            ],
        ),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][2][0]
    assert record.requirement_dispute == "asserts a measured property"
    assert update["claim_verification"][1][0].requirement_dispute == ""


def test_an_audit_disputing_a_requirement_flags_the_step():
    """An audit concluding no documents are needed disputes a requirement."""
    from klea_agent.nodes.verifying_claims import RequirementAudit

    state = _batch_state([1])
    state.step_evidence = {1: StepEvidenceRecord(required=True, domain="docs")}

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[
                RequirementAudit(
                    step_number=1,
                    evidence_required=False,
                    reason="reshapes data the user supplied",
                )
            ],
        ),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][1][0]
    assert record.verdict == "verified"
    assert record.requirement_dispute == "reshapes data the user supplied"


def test_an_audit_dispute_without_a_reason_flags_the_no_claim_record():
    """A disagreeing audit with no reason still flags the NO_CLAIM record."""
    from klea_agent.nodes.verifying_claims import (
        AUDIT_DISPUTE_REASON,
        NO_CLAIM_REASON,
        RequirementAudit,
    )

    state = _batch_state([1, 2])
    state.step_evidence = {
        1: StepEvidenceRecord(required=True, domain="docs"),
        2: StepEvidenceRecord(required=False),
    }

    update = _node()._update_state(
        ClaimVerificationSchema(
            claims=[_store_claim(1)],
            requirement_audit=[
                RequirementAudit(step_number=2, evidence_required=True, reason="")
            ],
        ),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][2][0]
    assert record.verdict == "unverified"
    assert record.reason == NO_CLAIM_REASON
    assert record.requirement_dispute == AUDIT_DISPUTE_REASON


def test_a_tool_output_record_is_admissible():
    """A tool_output claim with no locator is admissible."""
    record = ClaimVerification(
        step_number=2,
        claim="the tool returned X",
        origin="tool_output",
    )
    assert claim_record_error(record) is None


def test_a_tool_output_record_may_be_unverified_with_a_reason():
    """A tool_output claim may be recorded unverified with a reason."""
    record = ClaimVerification(
        step_number=2,
        claim="the tool returned X",
        origin="tool_output",
        verdict="unverified",
        reason="tool output is not a store source",
    )
    assert claim_record_error(record) is None


def test_a_tool_output_record_with_a_locator_is_rejected():
    """A tool_output claim must not carry a store locator."""
    record = ClaimVerification(
        step_number=2,
        claim="the tool returned X",
        origin="tool_output",
        source=StoreClaimSource(domain="neuro", file_name="paper.md"),
    )
    assert claim_record_error(record) == (
        "a tool-output claim must not carry a StoreClaimSource"
    )


def test_a_tool_output_record_never_verifies():
    """A tool_output claim can never reach the verified verdict."""
    record = ClaimVerification(
        step_number=2,
        claim="the tool returned X",
        origin="tool_output",
        verdict="verified",
    )
    assert claim_record_error(record) == "a tool-output claim is never verified"


def test_a_verified_tool_output_claim_is_stored_unverified():
    """An update_state call fails closed on a verified tool_output claim."""
    state = _batch_state([1])
    claim = ClaimVerification(
        step_number=1,
        claim="the tool returned X",
        origin="tool_output",
        verdict="verified",
    )

    update = _node()._update_state(
        ClaimVerificationSchema(claims=[claim]),
        state,
        LLMNodeContext(),
    )

    record = update["claim_verification"][1][0]
    assert record.verdict == "unverified"
    assert record.reason == "a tool-output claim is never verified"


def test_a_store_record_without_a_locator_is_still_rejected():
    """The store branch still requires its locator after the new origin."""
    record = ClaimVerification(
        step_number=2,
        claim="X causes Y",
        origin="store",
        quote="X causes Y.",
    )
    assert claim_record_error(record) == (
        "a store claim must carry a StoreClaimSource locator"
    )
