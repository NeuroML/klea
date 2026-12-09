#!/usr/bin/env python3
"""
Verifying claims node

The sole writer of ``claim_verification`` (ADR-0065).  It turns the model's
typed per-claim output into :class:`~klea_agent.schemas.ClaimVerification`
records and checks every record against the per-``origin`` rules before it is
stored, failing closed to an explicit ``unverified`` verdict rather than
silently accepting an unsupported claim.

See ``devdocs/system/scientific-mode.md`` 9.1-9.3 and ADR-0065.  The node
renders its decision prompt from ``prompts/VerifyingClaims_user.md``:
:meth:`VerifyingClaims._get_prompt_variables` supplies the four placeholders
that prompt consumes, and :meth:`VerifyingClaims._update_state` (plus the
module-level :func:`claim_record_error` helper) validates and stores every
record the model returns.

File: klea_agent/nodes/verifying_claims.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from typing import Any, ClassVar, Literal, override

from klea_utils.nodes.base import BaseLLMNode
from pydantic import BaseModel, Field

from klea_agent.schemas import ClaimVerification, KleaAgentState

logger = logging.getLogger(__name__)

#: The question the deterministic cannot-ground ask puts to the user once a
#: step's evidence lookup has spent its re-retrieval cap and its claims stay
#: ``unverified``.  The ask is raised in code, not by the model (ADR-0065), and
#: offers the existing three options: supply a source, switch to general
#: explicitly, or cancel.
CANNOT_GROUND_QUESTION = (
    "No supporting source was found for this step after 2 re-retrievals. "
    "Supply a source, switch to general explicitly, or cancel the run."
)


class ClaimVerificationSchema(BaseModel):
    """The verifying-claims node's structured output.

    Holds the claim records judged for the step(s) this invocation covers.
    Identity is positional -- a claim is identified by its position in
    ``claim_verification[step_number]`` -- so the records carry no id
    (ADR-0065).
    """

    #: One atomic, self-contained claim per record, each already annotated
    #: with its provenance (``origin`` plus ``source`` / ``cited_step`` /
    #: ``user_attribution``) and its supporting ``quote``.
    claims: list[ClaimVerification] = Field(default_factory=list)


def claim_record_error(
    record: ClaimVerification, *, expected_domain: str | None = None
) -> str | None:
    """Return why ``record`` breaks the per-origin claim rules, else ``None``.

    This is the per-origin validation helper owned by the sole writer
    (ADR-0065): ``VerifyingClaims._update_state`` calls it for every record
    before storing it.  The rules are enforced per ``origin``:

    * all origins: ``step_number > 0``, a non-empty ``claim``, and a reason
      whenever the verdict is ``unverified`` (``""`` means "not yet checked"
      and is exempt);
    * ``store``: a ``StoreClaimSource`` locator is present with non-empty
      ``domain`` and ``file_name``, a non-empty ``quote``, and -- when
      ``expected_domain`` is given -- a ``domain`` equal to it.  ``headings``
      are best-effort: an empty list is accepted.  Only this origin may reach
      ``verified``.
    * ``user_supplied``: no locator (``source is None``), a non-empty
      ``user_attribution``, and it never verifies (admitted as attributed,
      not as verified).
    * ``prior_work``: no locator, ``cited_step > 0``, and an empty verdict --
      operational verification is left to ``Evaluating``.

    Store-catalogue membership is deliberately not checked here: no curated
    source is configured today, so only the equality with the step's own
    retrieval domain can be enforced.

    :param record: The claim record to check.
    :param expected_domain: The retrieving-evidence domain for the step, when
        known.  ``None`` skips the domain-equality check.
    :returns: ``None`` when the record is admissible, otherwise a short ASCII
        reason line.
    """
    logger.debug(
        "claim_record_error: entry step=%s origin=%s verdict=%s has_source=%s",
        record.step_number,
        record.origin,
        record.verdict,
        record.source is not None,
    )
    if record.step_number <= 0:
        return "step_number must be a positive plan-step number"
    if not record.claim.strip():
        return "the claim must not be empty"
    if record.verdict == "unverified" and not record.reason.strip():
        return "an unverified claim must carry a reason"

    if record.origin == "store":
        source = record.source
        if source is None:
            return "a store claim must carry a StoreClaimSource locator"
        if not source.domain.strip():
            return "a store claim's source.domain must not be empty"
        if not source.file_name.strip():
            return "a store claim's source.file_name must not be empty"
        if not record.quote.strip():
            return "a store claim must carry a non-empty supporting quote"
        if expected_domain is not None and source.domain != expected_domain:
            return (
                "a store claim's source.domain must be the step's retrieval "
                f"domain ({expected_domain}), not ({source.domain})"
            )
        return None

    if record.origin == "user_supplied":
        if record.source is not None:
            return "a user-supplied claim must not carry a StoreClaimSource"
        if not record.user_attribution.strip():
            return "a user-supplied claim must name its user attribution"
        if record.verdict == "verified":
            return "a user-supplied claim is attributed, never verified"
        return None

    if record.origin == "prior_work":
        if record.source is not None:
            return "a prior-work claim must not carry a StoreClaimSource"
        if record.cited_step <= 0:
            return "a prior-work claim must cite a positive earlier plan step"
        if record.verdict != "":
            return "a prior-work claim's verdict is left to Evaluating; keep it empty"
        return None

    return None


def assurance_from_run(state: KleaAgentState) -> Literal["unverified", "verified"]:
    """Derive the run's two-valued assurance label from its own records.

    This is the pure aggregate behind ``Mode.assurance`` (ADR-0065): it reads
    the run's recorded per-step claim verdicts and retrieval evidence and
    returns ``verified`` only for a fully verified, evidence-requiring
    scientific run.  Every other path -- general mode, a run with no claim
    record, a step that was retrieved for but has no record, a failed-only
    evidence lookup, no store claim, or any store claim that is not
    ``verified`` -- returns the ``unverified`` default, so an unsupported
    answer is never presented as verified.

    Only a ``store`` claim carries a verdict that can reach ``verified``; a
    ``user_supplied`` claim is attributed and a ``prior_work`` claim's verdict
    is left to ``Evaluating``, so neither blocks the aggregate on its own.
    The function is deterministic and side-effect free: it calls no model and
    writes nothing.

    :param state: The graph state holding the mode, evidence and records.
    :returns: ``"verified"`` for a fully verified scientific run, otherwise
        ``"unverified"``.
    """
    evidence = state.evidence or {}
    records_by_step = state.claim_verification or {}
    logger.debug(
        "assurance_from_run: entry mode=%s evidence_steps=%s claim_steps=%s",
        state.mode.resolved,
        sorted(evidence),
        sorted(records_by_step),
    )

    label: Literal["unverified", "verified"] = "unverified"
    reason = "the run resolved to general mode"
    if state.mode.resolved == "scientific":
        if not records_by_step:
            reason = "no claim record was written"
        else:
            for step_number in sorted(evidence):
                records = records_by_step.get(step_number) or []
                step_evidence = evidence.get(step_number) or []
                if not records:
                    reason = f"step {step_number} has evidence but no claim record"
                    break
                if step_evidence and all(
                    getattr(entry, "failed", False) for entry in step_evidence
                ):
                    reason = f"step {step_number}'s evidence lookup failed"
                    break
            else:
                store_records = [
                    record
                    for records in records_by_step.values()
                    for record in records
                    if record.origin == "store"
                ]
                if not store_records:
                    reason = "no store claim was judged"
                elif any(record.verdict != "verified" for record in store_records):
                    reason = "a store claim is not verified"
                else:
                    label = "verified"
                    reason = ""
    logger.debug("assurance_from_run: exit label=%s reason=%s", label, reason or "-")
    return label


class VerifyingClaims(BaseLLMNode[KleaAgentState, ClaimVerificationSchema]):
    """Verify claim records and write ``claim_verification`` (ADR-0065).

    This node is the sole writer of the ``claim_verification`` state key: no
    other node sets a verdict, and its two duties are domain correctness (the
    source belongs to the approved catalogue domain for the step) and claim
    validity (the source actually supports the claim).

    It is judge-only and additive: :meth:`_update_state` returns a partial
    update and leaves every other channel untouched, writing only
    ``claim_verification`` plus -- when the bounded re-retrieval cap is spent
    without a verified claim -- the deterministic cannot-ground ``plan``
    update.  A record that breaks the per-origin rules is stored as an explicit
    ``unverified`` record with the reason, so a step always ends with a record
    present rather than a silent success.

    The node ships its prompt as ``prompts/VerifyingClaims_user.md``.  The
    base node injects the shared ``validation_feedback`` variable itself, so
    :meth:`_get_prompt_variables` supplies only the four placeholders that
    prompt consumes.
    """

    model_role = "chat"
    model_defaults: ClassVar[dict[str, Any]] = {
        "temperature": 0.0,
    }

    def __init__(
        self,
        logger: logging.Logger,
        label: str,
        llm_models: dict[str, Any],
        memory: bool = False,
    ):
        """Initialise the verifying-claims node.

        :param logger: Logger instance
        :param label: Human-readable label for UI progress display
        :param llm_models: ``{role: LLMModel}`` dict (from ``BaseLangGraph.llm_models``)
        :param memory: Whether to include recent conversation history
        """
        super().__init__(
            logger=logger,
            label=label,
            llm_models=llm_models,
            output_schema=ClaimVerificationSchema,
            memory=memory,
        )

    @override
    def _get_prompt_variables(self, state: KleaAgentState, ctx: Any) -> dict:
        """Build the prompt variables for the single verification call.

        Resolves the routed step the way ``RetrievingEvidence`` does (the first
        pending plan step) and renders the four placeholders
        ``prompts/VerifyingClaims_user.md`` consumes.  The two optional blocks
        go through :meth:`_optional_section`, so an absent block renders as the
        empty string rather than a bare heading.

        :param state: The graph state.
        :param ctx: Per-run node context; accepted to match the base hook and
            unused because the prompt reads the state alone.
        :returns: ``step_block``, ``evidence_block``, ``step_output_block``
            and ``domain_line``.
        """
        step = next(
            (
                item
                for item in state.plan.step_list
                if str(getattr(item, "status", "") or "").strip().lower() == "pending"
            ),
            None,
        )
        step_number = int(getattr(step, "step_number", 0) or 0)
        evidence = (state.evidence or {}).get(step_number, [])
        outputs = state.step_outputs.get(step_number, [])

        domains = getattr(state, "evidence_domain", None)
        domain = ""
        if isinstance(domains, dict):
            domain = str(domains.get(step_number, "") or "")
        elif domains:
            domain = str(domains)

        summary = str(getattr(step, "summary", "") or "")
        step_lines = [f"Step {step_number}: {summary}"]
        criteria = str(getattr(step, "success_criteria", "") or "")
        if criteria:
            step_lines.append(f"Success criteria: {criteria}")
        kind = str(getattr(step, "kind", "") or "")
        if kind:
            step_lines.append(f"Kind: {kind}")

        evidence_lines: list[str] = []
        for record in evidence:
            record_domain = str(getattr(record, "domain", "") or "")
            if record_domain:
                evidence_lines.append(f"Domain: {record_domain}")
            file_name = str(getattr(record, "file_name", "") or "")
            if file_name:
                raw_headings = getattr(record, "headings", None) or []
                headings = " / ".join(str(item) for item in raw_headings)
                line = f"- {file_name}"
                if headings:
                    line = f"{line} ({headings})"
                evidence_lines.append(line)
            if getattr(record, "failed", False):
                evidence_lines.append("The lookup failed; no source was retrieved.")

        output_lines = [entry.render() for entry in outputs]
        return {
            "step_block": "\n".join(step_lines),
            "evidence_block": self._optional_section(
                "Retrieved evidence", "\n".join(evidence_lines)
            ),
            "step_output_block": self._optional_section(
                "Step output", "\n\n".join(output_lines)
            ),
            "domain_line": domain or "(none)",
        }

    @override
    def _get_default_error_result(self, ctx: Any) -> ClaimVerificationSchema:
        """Return an empty claim set when the model produced no usable output.

        Nothing is stored for the failed invocation: an absent record never
        becomes a silent success, and :meth:`_update_state` stays the only
        place that writes ``claim_verification``.
        """
        self.logger.error(
            "VerifyingClaims._get_default_error_result: claim verification "
            "failed; returning an empty claim set"
        )
        return ClaimVerificationSchema()

    def _cannot_ground_ask(
        self,
        state: KleaAgentState,
        per_step: dict[int, list[ClaimVerification]],
    ) -> dict[str, Any]:
        """Return the deterministic cannot-ground ask, or an empty update.

        ADR-0065 raises the ask in code, not by the model: once a step's
        evidence lookup has spent the ``MAX_RETRIEVALS`` re-retrieval cap and
        its claims are still ``unverified``, the step is blocked with its
        question (``StepSchema.needs_input``) and ``plan.status`` becomes
        ``needs_input``, which the evaluation router sends to ``Awaiting
        input``.

        The ask fires once: the blocked step is no longer ``pending``, and both
        this node and ``Retrieving evidence`` resolve only the first ``pending``
        step, so a later invocation cannot select it again.  A soft
        ``unverified`` claim -- one whose step has not spent the cap, or which
        never went through ``Retrieving evidence`` -- produces no plan update
        and proceeds to ``Evaluating``.

        :param state: The graph state holding the evidence and attempt counts.
        :param per_step: The records stored for this invocation, by step.
        :returns: ``{"plan": PlanSchema}`` carrying the blocked step and the
            ``needs_input`` status, or ``{}`` when no ask is due.
        """
        from klea_agent.nodes.retrieving_evidence import MAX_RETRIEVALS

        evidence = state.evidence or {}
        attempts = state.evidence_attempts or {}
        step_list = list(state.plan.step_list)
        blocked: list[int] = []
        for step_number in sorted(per_step):
            records = per_step[step_number]
            if not any(record.verdict == "unverified" for record in records):
                continue
            if step_number not in evidence:
                continue
            if int(attempts.get(step_number, 0) or 0) < MAX_RETRIEVALS:
                continue
            for index, step in enumerate(step_list):
                if int(getattr(step, "step_number", 0) or 0) != step_number:
                    continue
                if step.status != "pending":
                    continue
                step_list[index] = step.model_copy(
                    update={
                        "status": "failed",
                        "needs_input": [CANNOT_GROUND_QUESTION],
                    }
                )
                blocked.append(step_number)
                break
        if not blocked:
            return {}
        self.logger.warning(
            "VerifyingClaims._cannot_ground_ask: blocking step(s) %s after the "
            "re-retrieval cap",
            blocked,
        )
        plan = state.plan.model_copy(
            update={"step_list": step_list, "status": "needs_input"}
        )
        return {"plan": plan}

    @override
    def _update_state(
        self, result: ClaimVerificationSchema, state: KleaAgentState, ctx: Any
    ) -> dict[str, Any]:
        """Store the checked claim records as the sole writer of the key.

        Writes ``claim_verification``: the state's existing records are
        copied, and only the step keys present in ``result.claims`` are
        replaced, so an earlier step's records survive.  The deterministic
        cannot-ground ask adds a ``plan`` update too; no other channel is
        written (ADR-0065).

        Each record passes :func:`claim_record_error` first.  An inadmissible
        record is replaced by an explicit ``unverified`` record carrying the
        rule it broke, so the step still ends with a record present and never
        with a silent success.

        When a step's claims stay ``unverified`` after its evidence lookup
        spent the ``MAX_RETRIEVALS`` cap, :meth:`_cannot_ground_ask` raises the
        ask in code: the blocked step gains its question and the plan becomes
        ``needs_input`` (ADR-0065).
        """
        self.logger.debug(
            "VerifyingClaims._update_state: entry claims=%d steps=%s",
            len(result.claims),
            sorted({record.step_number for record in result.claims}),
        )

        per_step: dict[int, list[ClaimVerification]] = {}
        for record in result.claims:
            error = claim_record_error(record, expected_domain=None)
            if error:
                self.logger.warning(
                    "VerifyingClaims._update_state: rejected %s claim for step %d: %s",
                    record.origin,
                    record.step_number,
                    error,
                )
                record = ClaimVerification(
                    step_number=record.step_number,
                    claim=record.claim,
                    origin=record.origin,
                    verdict="unverified",
                    reason=error,
                )
            per_step.setdefault(record.step_number, []).append(record)

        records = dict(state.claim_verification)
        records.update(per_step)
        self.logger.debug(
            "VerifyingClaims._update_state: stored steps=%s total_steps=%d",
            sorted(per_step),
            len(records),
        )
        update: dict[str, Any] = {"claim_verification": records}
        update.update(self._cannot_ground_ask(state, per_step))
        self.logger.debug(
            "VerifyingClaims._update_state: ask_raised=%s", "plan" in update
        )
        return update
