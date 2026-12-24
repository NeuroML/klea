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
from klea_utils.nodes.tools_picker import MAX_BATCH_STEPS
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

#: The claim text written into the fail-closed record a selected step gets when
#: the model returned no claim for it (ADR-0065).  It names the gap instead of
#: leaving the step without a record, and its ``store`` origin keeps the run
#: ``unverified``.
NO_CLAIM_TEXT = "(no claim was assessed for this step)"

#: The reason carried by a :data:`NO_CLAIM_TEXT` fail-closed record.
NO_CLAIM_REASON = "no claim was assessed for this step, so nothing could be verified"

#: The ``requirement_dispute`` flag written onto the synthesised fail-closed
#: record of an exempted step that supplied no claim: the exemption is the
#: direction to dispute, because a step kept out of document retrieval still
#: owed the run a claim to assess.
NO_CLAIM_DISPUTE = (
    "the step was exempted from documents yet supplied no claim to assess, "
    "so the exemption is disputed"
)

#: The fallback reason for a requirement dispute when the verifier's audit
#: entry disagreed with the recorded requirement but gave no reason.
AUDIT_DISPUTE_REASON = (
    "the evidence-requirement audit disagreed with the recorded requirement"
)


def _claim_status(record: Any) -> str:
    """Return the display status of one claim record.

    The verdict is carried verbatim when set (``verified`` / ``unverified``);
    the empty "not yet checked" verdict reads as ``unchecked``.

    :param record: The stored claim record.
    :returns: The status shown in the notice and the inspection pane.
    """
    verdict = str(getattr(record, "verdict", "") or "").strip()
    return verdict or "unchecked"


def _claim_item(record: Any) -> str:
    """Return ``[<status>] <claim>`` for one claim record, plus its reason.

    The claim text is truncated with the shared one-line truncation helper
    (``truncate_plan_goal``) so the notice and the pane summary stay short;
    the full claim and reason stay in the ``details`` payload.

    :param record: The stored claim record.
    :returns: The rendered item, with `` - <reason>`` appended when the record
        carries a reason.
    """
    from klea_agent.nodes.retrieving_evidence import EVIDENCE_EXCERPT_MAX_CHARS
    from klea_agent.schemas import truncate_plan_goal

    claim = (
        truncate_plan_goal(
            str(getattr(record, "claim", "") or ""),
            max_chars=EVIDENCE_EXCERPT_MAX_CHARS,
            reserve_ellipsis=False,
        )
        or "(none)"
    )
    reason = str(getattr(record, "reason", "") or "").strip()
    item = f"[{_claim_status(record)}] {claim}"
    if reason:
        item = f"{item} - {reason}"
    return item


def _claim_notice_lines(
    round_records: dict[int, list[ClaimVerification]],
    update: dict[str, Any],
    exempt_steps: set[int] | None = None,
) -> list[str]:
    """Return the per-step notice lines for one claim-verification round.

    Each step with claim records gets a ``Step <n>:`` header followed by one
    ``  - [<status>] <claim>`` line per claim (its reason appended when one
    was given), so the notice lists the claims instead of only their counts.

    ``exempt_steps`` are the verifier-agreed exemptions: selected steps with
    no claim record because the audit accepted their recorded exemption.
    """
    exempt = set(exempt_steps or ())
    lines: list[str] = []
    for step_number in sorted(set(round_records) | exempt):
        records = round_records.get(step_number) or []
        if not records and step_number in exempt:
            lines.append(f"Step {step_number}: no evidence required")
            continue
        lines.append(f"Step {step_number}:")
        for record in records:
            lines.append(f"  - {_claim_item(record)}")
    if update.get("plan"):
        lines.append("Overall: cannot ground - needs input")
    return lines


def _selected_steps(state: KleaAgentState) -> list[Any]:
    """Return the plan steps this invocation verifies: one homogeneous round.

    The verifier judges every step a batch dispatched in one round, so it uses
    the same batch key as the operational evaluator: ``PlanSchema.next_batch``
    capped at ``MAX_BATCH_STEPS``.  The steps are still ``pending`` when this
    node runs, because ``Verifying claims`` resolves them before ``Evaluating``
    does.

    :param state: The graph state holding the plan.
    :returns: The round's steps, in step order; ``[]`` when the plan is absent
        or carries no batch.
    """
    plan = getattr(state, "plan", None)
    if plan is None or not hasattr(plan, "next_batch"):
        return []
    return list(plan.next_batch(MAX_BATCH_STEPS))


# Per-step evidence-requirement audit returned by the verifier: one entry per
# listed step, naming the step it audits and the verifier's own conclusion
# about whether that step needs documents.  It is a per-call output model and
# is never stored in the checkpoint state.
class RequirementAudit(BaseModel):
    #: The plan-step number this audit entry judges.
    step_number: int = 0
    #: The verifier's conclusion: ``True`` when the step needs documents.
    evidence_required: bool = True
    #: One short reason for that conclusion.
    reason: str = ""


# The LLM output schema for this node (Rule 6 applies to it directly).
# Identity is positional -- a claim is identified by its position in
# ``claim_verification[step_number]`` -- so the records carry no id (ADR-0065).
class ClaimVerificationSchema(BaseModel):
    # The per-record ``requirement_dispute`` routing flag is carried by
    # ``ClaimVerification``, the record model this schema's ``claims`` list
    # uses, so the model sets it alongside each claim.
    #: One atomic, self-contained claim per record, each already annotated
    #: with its provenance (``origin`` plus ``source`` / ``cited_step`` /
    #: ``user_attribution``) and its supporting ``quote``.
    claims: list[ClaimVerification] = Field(default_factory=list)
    #: One entry per listed step carrying the verifier's evidence-requirement
    #: audit: the step's number, whether it needs documents, and why.
    requirement_audit: list[RequirementAudit] = Field(default_factory=list)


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
    * ``tool_output``: no locator and never ``verified`` -- a claim about what
      a tool returned is not a store source.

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
        f"claim_record_error: entry {record.step_number = } {record.origin = } "
        f"{record.verdict = } {bool(record.source) = }"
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

    if record.origin == "tool_output":
        if record.source is not None:
            return "a tool-output claim must not carry a StoreClaimSource"
        if record.verdict == "verified":
            return "a tool-output claim is never verified"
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
    step_records = dict(getattr(state, "step_evidence", None) or {})
    records_by_step = state.claim_verification or {}
    # The merged per-step records carry ``required``, ``domain`` and
    # ``attempts``; their nested list carries the individual attempts.
    evidence = {
        number: list(getattr(record, "evidence", None) or [])
        for number, record in step_records.items()
    }
    logger.debug(
        f"assurance_from_run: entry {state.mode.resolved = } "
        f"{sorted(evidence) = } {sorted(records_by_step) = }"
    )

    label: Literal["unverified", "verified"] = "unverified"
    reason = "the run resolved to general mode"
    if state.mode.resolved == "scientific":
        if not records_by_step:
            reason = "no claim record was written"
        else:
            for step_number in sorted(set(evidence) | set(records_by_step)):
                record = step_records.get(step_number)
                # A step with no record is required (fail-closed); only an
                # explicit ``required=False`` record exempts it from the
                # document-need check, and only then are attempts inspected.
                if record is not None and not bool(getattr(record, "required", True)):
                    continue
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
    logger.debug(f"assurance_from_run: exit {label = } {reason = }")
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
        """Build the prompt variables for the round's single verification call.

        Verifies every step of the round, so it renders the four placeholders
        ``prompts/VerifyingClaims_user.md`` consumes for each selected step,
        grouped per step.  The two optional blocks go through
        :meth:`_optional_section`, so a wholly absent block renders as the empty
        string rather than a bare heading.

        :param state: The graph state.
        :param ctx: Per-run node context; accepted to match the base hook and
            unused because the prompt reads the state alone.
        :returns: ``step_block``, ``evidence_block``, ``step_output_block``
            and ``domain_line``.
        """
        steps = _selected_steps(state)
        records = dict(getattr(state, "step_evidence", None) or {})

        step_blocks: list[str] = []
        evidence_blocks: list[str] = []
        output_blocks: list[str] = []
        domain_lines: list[str] = []
        for step in steps:
            step_number = int(getattr(step, "step_number", 0) or 0)
            summary = str(getattr(step, "summary", "") or "")
            step_lines = [f"### Step {step_number}", "", summary or "(no summary)"]
            criteria = str(getattr(step, "success_criteria", "") or "")
            if criteria:
                step_lines.append(f"Success criteria: {criteria}")
            kind = str(getattr(step, "kind", "") or "")
            if kind:
                step_lines.append(f"Kind: {kind}")
            step_blocks.append("\n".join(step_lines))

            step_record = records.get(step_number)
            exempt = step_record is not None and not bool(
                getattr(step_record, "required", True)
            )
            record_lines: list[str] = [f"### Step {step_number}"]
            if exempt:
                record_lines.append(
                    "Evidence not required: no lookup was run for this step."
                )
            raw_reason = getattr(step_record, "reason", "")
            requirement_reason = str(raw_reason or "").strip()
            if requirement_reason:
                record_lines.append(f"Requirement reason: {requirement_reason}")
            for record in getattr(step_record, "evidence", None) or []:
                record_domain = str(getattr(record, "domain", "") or "")
                if record_domain:
                    record_lines.append(f"Domain: {record_domain}")
                file_name = str(getattr(record, "file_name", "") or "")
                if file_name:
                    raw_headings = getattr(record, "headings", None) or []
                    headings = " / ".join(str(item) for item in raw_headings)
                    line = f"- {file_name}"
                    if headings:
                        line = f"{line} ({headings})"
                    record_lines.append(line)
                for hit_index, hit in enumerate(
                    getattr(record, "hits", None) or [], start=1
                ):
                    hit_file = str(getattr(hit, "file_name", "") or "") or "(none)"
                    raw_hit_headings = getattr(hit, "headings", None) or []
                    hit_headings = " / ".join(str(item) for item in raw_hit_headings)
                    hit_headings = hit_headings or "(none)"
                    record_lines.append(
                        f"  - Hit {hit_index}: file: {hit_file}; "
                        f"headings: {hit_headings}"
                    )
                    hit_text = str(getattr(hit, "text", "") or "") or "(none)"
                    record_lines.append(f"    Text: {hit_text}")
                if getattr(record, "failed", False):
                    record_lines.append("The lookup failed; no source was retrieved.")
            if not exempt and len(record_lines) == 1:
                record_lines.append("No evidence was retrieved for this step.")
            evidence_blocks.append("\n".join(record_lines))

            output_lines: list[str] = [f"### Step {step_number}"]
            outputs = state.step_outputs.get(step_number, [])
            output_lines.extend(entry.render() for entry in outputs)
            if len(output_lines) == 1:
                output_lines.append("No output was recorded for this step.")
            output_blocks.append("\n".join(output_lines))

            domain = str(getattr(step_record, "domain", "") or "")
            domain_lines.append(f"Step {step_number}: {domain or '(none)'}")

        self.logger.debug(f"{len(steps) = }")
        return {
            "step_block": "\n\n".join(step_blocks) or "(no runnable step)",
            "evidence_block": self._optional_section(
                "Retrieved evidence", "\n\n".join(evidence_blocks)
            ),
            "step_output_block": self._optional_section(
                "Step output", "\n\n".join(output_blocks)
            ),
            "domain_line": "\n".join(domain_lines) or "(none)",
        }

    @override
    def _get_default_error_result(self, ctx: Any) -> ClaimVerificationSchema:
        """Return an empty claim set when the model produced no usable output.

        No claim is stored for the failed call itself: the empty set flows
        through :meth:`_update_state`, which writes one explicit
        ``unverified`` record for every step of the round it returned nothing
        for, so a failed invocation never reads as a silent success and an
        earlier record is never overwritten.  ``_update_state`` stays the only
        place that writes ``claim_verification``.
        """
        self.logger.error("claim verification failed; returning an empty claim set")
        return ClaimVerificationSchema()

    def _inspect_payload(
        self,
        state: KleaAgentState,
        round_records: dict[int, list[ClaimVerification]],
        missing: list[int],
        update: dict[str, Any],
        ctx: Any = None,
        result: ClaimVerificationSchema | None = None,
    ) -> Any:
        """Build this round's inspection payload from the final records.

        Reads the records :meth:`_update_state` is storing -- after
        :func:`claim_record_error` validation and the ``NO_CLAIM`` synthesis,
        so the pane can never show a claim as verified while an ``unverified``
        record is written -- plus the steps the model returned no claim for
        and whether the deterministic cannot-ground ask blocked the plan.

        :param state: The graph state, used to compute the run's assurance
            from this round's update.
        :param round_records: The records stored for this round, by step.
        :param missing: The selected steps the model returned no claim for.
        :param update: The state update :meth:`_update_state` is returning.
        :returns: The ``inspect`` payload.
        """
        from klea_utils.llm import (
            extract_llm_output_content,
            prompt_value_to_messages,
        )
        from klea_utils.nodes.abstract import NodeStreamData

        rows: list[dict[str, Any]] = []
        for number in sorted(round_records):
            for record in round_records[number]:
                rows.append(
                    {
                        "step_number": int(
                            getattr(record, "step_number", number) or number
                        ),
                        "claim": str(getattr(record, "claim", "") or ""),
                        "origin": str(getattr(record, "origin", "") or ""),
                        "verdict": str(getattr(record, "verdict", "") or ""),
                        "status": _claim_status(record),
                        "reason": str(getattr(record, "reason", "") or ""),
                        "requirement_dispute": str(
                            getattr(record, "requirement_dispute", "") or ""
                        ),
                    }
                )
        unverified_steps = sorted(
            {row["step_number"] for row in rows if row["verdict"] != "verified"}
        )
        verified_steps = sorted(
            {row["step_number"] for row in rows} - set(unverified_steps)
        )
        plan_blocked = "plan" in update
        assurance = assurance_from_run(state.model_copy(update=update))
        self.logger.debug(
            f"{len(round_records) = } "
            f"{len(verified_steps) = } {len(unverified_steps) = } "
            f"{plan_blocked = } {assurance = }"
        )
        audit_rows: list[dict[str, Any]] = []
        if result is not None:
            for audit in getattr(result, "requirement_audit", None) or []:
                audit_rows.append(
                    {
                        "step_number": int(getattr(audit, "step_number", 0) or 0),
                        "evidence_required": bool(
                            getattr(audit, "evidence_required", True)
                        ),
                        "reason": str(getattr(audit, "reason", "") or ""),
                    }
                )
        details: dict[str, Any] = {}
        if ctx is not None:
            prompt = getattr(ctx, "prompt", None)
            if prompt is not None:
                details["input_prompt"] = prompt_value_to_messages(prompt)
            output = getattr(ctx, "output", None)
            if output is not None:
                details["unprocessed_output"] = extract_llm_output_content(output)
        details["requirement_audit"] = audit_rows
        details.update(
            {
                "claims": rows,
                "unverified_steps": unverified_steps,
                "missing_steps": sorted(missing),
                "plan_blocked": plan_blocked,
                "assurance": assurance,
            }
        )
        self.logger.debug(f"{len(audit_rows) = } {len(details) = }")
        summary = "; ".join(
            f"Step {number} {_claim_item(record)}"
            for number in sorted(round_records)
            for record in round_records[number]
        )
        if not summary:
            summary = f"{len(round_records)} step(s); no claim recorded"
        return NodeStreamData(
            heading="Claim Verification",
            summary=summary,
            details=details,
        )

    @override
    def _get_inspect(self, state: KleaAgentState, ctx: Any) -> Any:
        """Return this round's inspection-pane entry.

        The payload is built by :meth:`_update_state` from the round's final
        records and left on the per-run *ctx*: the state seen here is the
        round's input state, so it carries none of this round's records.  The
        ``claim_verification`` write stays with :meth:`_update_state`
        (ADR-0065); this hook only reports it (ADR-0013/0040).

        :param state: The graph state (the payload is per-run, from *ctx*).
        :param ctx: Per-run node context carrying the captured payload.
        :returns: The ``inspect`` payload, or ``None`` when no payload was
            captured for this run.
        """
        payload = getattr(ctx, "inspect_payload", None)
        if payload is None:
            self.logger.debug("no payload captured")
            return None
        details = payload.details or {}
        claims = details.get("claims") or []
        unverified = details.get("unverified_steps") or []
        plan_blocked = bool(details.get("plan_blocked", False))
        self.logger.debug(f"{len(claims) = } {len(unverified) = } {plan_blocked = }")
        return payload

    def _cannot_ground_ask(
        self,
        state: KleaAgentState,
        round_records: dict[int, list[ClaimVerification]],
    ) -> dict[str, Any]:
        """Return the deterministic cannot-ground ask, or an empty update.

        ADR-0065 raises the ask in code, not by the model: once a step's
        evidence lookup has spent the ``MAX_RETRIEVALS`` re-retrieval cap and
        its claims are still ``unverified``, the step is blocked with its
        question (``StepSchema.needs_input``) and ``plan.status`` becomes
        ``needs_input``, which the evaluation router sends to ``Awaiting
        input``.

        The ask fires once: the blocked step is no longer ``pending``, and both
        this node and ``Retrieving evidence`` resolve only the ``pending`` steps
        of the round, so a later invocation cannot select one again.  It reads
        every record this invocation stored for the round, including the
        synthesised ``NO_CLAIM`` record of a selected step the model omitted, so
        an unclaimed cap-spent step blocks the run instead of passing silently.
        A soft ``unverified`` claim -- one whose step has not spent the cap, or
        which never went through ``Retrieving evidence`` -- produces no plan
        update and proceeds to ``Evaluating``.

        :param state: The graph state holding the evidence and attempt counts.
        :param round_records: The records stored for this invocation, by step,
            as written to ``claim_verification``.
        :returns: ``{"plan": PlanSchema}`` carrying the blocked steps and the
            ``needs_input`` status, or ``{}`` when no ask is due.
        """
        from klea_agent.nodes.retrieving_evidence import MAX_RETRIEVALS

        step_records = dict(getattr(state, "step_evidence", None) or {})
        step_list = list(state.plan.step_list)
        blocked: list[int] = []
        for step_number in sorted(round_records):
            records = round_records[step_number]
            if not any(record.verdict == "unverified" for record in records):
                continue
            step_record = step_records.get(step_number)
            # A step with no record is required (fail-closed) but has spent no
            # attempt, so it stays below the cap.
            if step_record is not None and not bool(
                getattr(step_record, "required", True)
            ):
                continue
            if int(getattr(step_record, "attempts", 0) or 0) < MAX_RETRIEVALS:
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
            "blocking step(s) %s after the re-retrieval cap",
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
        copied, and only the steps this invocation judged are replaced, so an
        earlier step's records survive.  The deterministic cannot-ground ask
        adds a ``plan`` update too; no other channel is written (ADR-0065).

        Every selected step of the round ends with at least one record, unless
        its recorded exemption is agreed (see below).  Each
        returned record passes :func:`claim_record_error` first, with the
        step's merged ``step_evidence`` record ``domain`` as ``expected_domain``; an
        inadmissible record is replaced by an explicit ``unverified`` record
        carrying the rule it broke.  A record whose ``step_number`` is not a
        selected step is dropped, so a stray record cannot overwrite another
        step's records.  A selected step the model returned no claim for --
        and that carries no earlier record -- gets one explicit
        ``unverified`` record (:data:`NO_CLAIM_REASON`), so a missing record
        never reads as a silent success.

        A verifier-agreed exemption is the one exception: an audit entry
        concluding ``evidence_required`` false for a step recorded
        ``required`` false stores no claim record at all.  Its claims are
        dropped, no ``NO_CLAIM`` record is synthesised, any stale record is
        removed and the step stays absent from ``claim_verification``.  A step
        with no audit entry keeps the fail-closed path above.

        A disagreeing audit entry (``evidence_required`` differing from the
        step's recorded ``required`` flag) writes the audit's reason as the
        ``requirement_dispute`` on that step's stored records in either
        direction, and on the synthesised ``NO_CLAIM`` record when the step
        returned no claim, so the flag is never lost.  An agreeing or absent
        audit entry writes no dispute.

        When a step's claims stay ``unverified`` after its evidence lookup
        spent the ``MAX_RETRIEVALS`` cap, :meth:`_cannot_ground_ask` raises the
        ask in code: the blocked step gains its question and the plan becomes
        ``needs_input`` (ADR-0065).  The ask reads every record this invocation
        stored for the round, so a synthesised ``NO_CLAIM`` record raises it
        too: an unclaimed cap-spent step is blocked rather than passing
        silently.
        """
        self.logger.debug(f"entry {len(result.claims) = }")

        selected_numbers = {
            int(getattr(step, "step_number", 0) or 0) for step in _selected_steps(state)
        }
        step_records = dict(getattr(state, "step_evidence", None) or {})

        # Join the verifier's requirement audit with the recorded requirement
        # before any claim is validated: an audit entry that agrees with a
        # recorded exemption (``evidence_required`` false and the step's merged
        # record ``required`` false) exempts the step from a claim record
        # altogether, so its claims are dropped instead of validated.
        audits: dict[int, RequirementAudit] = {}
        for audit in getattr(result, "requirement_audit", None) or []:
            audit_number = int(getattr(audit, "step_number", 0) or 0)
            if audit_number <= 0:
                self.logger.warning(f"ignoring audit with {audit_number = }")
                continue
            if selected_numbers and audit_number not in selected_numbers:
                self.logger.warning(f"ignoring audit for unselected {audit_number = }")
                continue
            audits.setdefault(audit_number, audit)

        disputes: dict[int, str] = {}
        for step_number, audit in sorted(audits.items()):
            recorded_required = bool(
                getattr(step_records.get(step_number), "required", True)
            )
            if bool(getattr(audit, "evidence_required", True)) == recorded_required:
                continue
            reason = str(getattr(audit, "reason", "") or "").strip()
            disputes[step_number] = reason or AUDIT_DISPUTE_REASON
        agreed_exempt: set[int] = set()
        for step_number, audit in sorted(audits.items()):
            recorded_required = bool(
                getattr(step_records.get(step_number), "required", True)
            )
            audit_required = bool(getattr(audit, "evidence_required", True))
            if not audit_required and not recorded_required:
                agreed_exempt.add(step_number)
        self.logger.debug(f"{sorted(audits) = } {sorted(agreed_exempt) = }")

        per_step: dict[int, list[ClaimVerification]] = {}
        for record in result.claims:
            if selected_numbers and record.step_number not in selected_numbers:
                self.logger.warning(
                    f"ignoring {record.origin = } "
                    f"claim for unselected {record.step_number = }"
                )
                continue
            if record.step_number in agreed_exempt:
                self.logger.warning(
                    f"dropping {record.origin = } claim for agreed-exempt "
                    f"{record.step_number = }"
                )
                continue
            step_record = step_records.get(record.step_number)
            step_domain = str(getattr(step_record, "domain", "") or "")
            error = claim_record_error(record, expected_domain=step_domain or None)
            if error:
                self.logger.warning(
                    f"rejected {record.origin = } "
                    f"claim for {record.step_number = }: {error = }"
                )
                record = ClaimVerification(
                    step_number=record.step_number,
                    claim=record.claim,
                    origin=record.origin,
                    verdict="unverified",
                    reason=error,
                    requirement_dispute=record.requirement_dispute,
                )
            per_step.setdefault(record.step_number, []).append(record)

        records = dict(state.claim_verification)
        records.update(per_step)
        for step_number, dispute in sorted(disputes.items()):
            existing = records.get(step_number) or []
            if existing:
                records[step_number] = [
                    record.model_copy(update={"requirement_dispute": dispute})
                    for record in existing
                ]
        for step_number in sorted(agreed_exempt):
            records.pop(step_number, None)
        missing = sorted(
            number
            for number in selected_numbers
            if number not in records and number not in agreed_exempt
        )
        for step_number in missing:
            # A step the verifier exempted from documents that supplied no
            # claim is disputed the other way: it owed the run a claim.  A
            # recordless step with no exemption carries no flag.
            exempt = not bool(getattr(step_records.get(step_number), "required", True))
            records[step_number] = [
                ClaimVerification(
                    step_number=step_number,
                    claim=NO_CLAIM_TEXT,
                    origin="store",
                    verdict="unverified",
                    reason=NO_CLAIM_REASON,
                    requirement_dispute=disputes.get(step_number)
                    or (NO_CLAIM_DISPUTE if exempt else ""),
                )
            ]
        self.logger.debug(
            f"stored {sorted(per_step) = } {missing = } {len(records) = }"
        )
        round_records = {
            number: records[number] for number in selected_numbers if number in records
        }
        self.logger.debug(f"{len(records) = }")
        update: dict[str, Any] = {"claim_verification": records}
        update.update(self._cannot_ground_ask(state, round_records))
        self.logger.debug(f"{'plan' in update = }")
        payload = self._inspect_payload(
            state, round_records, missing, update, ctx, result
        )
        if ctx is not None:
            try:
                ctx.inspect_payload = payload
            except (AttributeError, ValueError):
                self.logger.debug("per-run context refused the inspection payload")
        notice_lines = _claim_notice_lines(round_records, update, agreed_exempt)
        if notice_lines:
            self._emit_notice("\n".join(notice_lines))
        return update
