#!/usr/bin/env python3
"""
Operational evaluator node

See ``devdocs/system/agent-general-path-control-flow.md`` and
``devdocs/system/c4-component-agent.md``; ADR-0035.

File: klea_agent/nodes/operational_evaluator.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from typing import Any, ClassVar, override

from klea_utils.llm import extract_llm_output_content, prompt_value_to_messages
from klea_utils.nodes.abstract import NodeStreamData
from klea_utils.nodes.base import BaseLLMNode
from klea_utils.nodes.context import LLMNodeContext
from klea_utils.nodes.tools_picker import MAX_BATCH_STEPS
from klea_utils.tools import tool_call_errors
from langchain_core.messages import AIMessage

from klea_agent.nodes.plan_content import plan_content_blocks
from klea_agent.schemas import (
    EVALUATION_OVERALL_LABELS,
    STEP_VERDICT_LABELS,
    EvaluationSchema,
    KleaAgentState,
    PlanSchema,
    StepEvaluation,
)

logger = logging.getLogger(__name__)


def _notice_step_line(verdict: StepEvaluation) -> str:
    """Return one human-readable step line for the transcript notice."""
    logger.debug(
        "_notice_step_line: entry step=%s verdict=%s",
        verdict.step_number,
        verdict.verdict,
    )
    label = STEP_VERDICT_LABELS.get(verdict.verdict, verdict.verdict.upper())
    reason = verdict.reason.strip()
    line = f"Step {verdict.step_number}: {label}"
    return f"{line} - {reason}" if reason else line


class OperationalEvaluator(BaseLLMNode[KleaAgentState, EvaluationSchema]):
    """General-mode evaluator: operational, not epistemic (ADR-0035).

    Runs after every Act batch and judges the goal and the current step (or,
    with no plan, the request directly) against its success criteria.  It emits
    an explicit ``evaluation`` verdict and advances the plan -- but it is
    **judge-only**: it never generates the user-facing answer, which is a
    separate synthesis stage (``AnswerFromResults``).  Keeping judgement and
    generation apart lets the same judge contract serve as the independent
    scientific verifier (ADR-0029 invariant 7).

    It resolves each judged step (``step_done`` / ``step_skipped`` /
    ``step_incomplete`` / ``need_replan``) and completes the plan only on
    ``plan_done`` with no pending step left (goal-authoritative, ADR-0035).
    Scientific mode uses a separate, independent, epistemic verifier instead
    of this node.
    """

    model_role = "chat"
    model_defaults: ClassVar[dict[str, Any]] = {
        "temperature": 0.0,
    }
    #: One retry to correct an evaluation that conflicts with the plan's step
    #: statuses (see :meth:`_validate_result`) before failing closed.
    max_validation_retries: ClassVar[int] = 1
    include_model_identity = True

    def __init__(
        self,
        logger: logging.Logger,
        label: str,
        llm_models: dict[str, Any],
        memory: bool = False,
        max_step_attempts: int = 6,
        max_automated_plan_revisions: int = 8,
    ):
        """Initialise the operational evaluator.

        :param logger: Logger instance
        :param label: Human-readable label for UI progress display
        :param llm_models: ``{role: LLMModel}`` dict (from ``BaseLangGraph.llm_models``)
        :param memory: Whether to include recent conversation history
        :param max_step_attempts: Non-advancing (``step_incomplete``)
            evaluations allowed for one step before escalating to a replan
        :param max_automated_plan_revisions: The Planner's automated-replan
            budget (same value).  A review-readiness replan consumes it; at the
            boundary the Evaluator stops replanning and lets the gate fire, so a
            readiness issue can never exhaust the budget into a failed run.
        """
        super().__init__(
            logger=logger,
            label=label,
            llm_models=llm_models,
            output_schema=EvaluationSchema,
            memory=memory,
        )
        self.max_step_attempts = max_step_attempts
        self.max_automated_plan_revisions = max_automated_plan_revisions

    def _observations_text(self, state: KleaAgentState) -> str:
        """Render the batch's step outputs plus their dependency closure.

        The Evaluator judges only the current batch, so earlier results matter
        just for the steps that batch transitively depends on; every other
        recorded step is omitted to keep the prompt bounded
        (ADR-0041/ADR-0051).  The rendering itself is shared with the other
        consumers through :func:`klea_agent.evidence.render_step_observations`
        (deferred import to avoid a module-level cycle with ``schemas``).
        """
        self.logger.debug(
            "OperationalEvaluator._observations_text: entry plan_status=%s steps=%d",
            state.plan.status,
            len(state.plan.step_list),
        )
        from klea_agent.evidence import depends_on_closure, render_step_observations

        batch_numbers = {
            step.step_number for step in state.plan.next_batch(MAX_BATCH_STEPS)
        }
        by_number = {step.step_number: step for step in state.plan.step_list}
        numbers = batch_numbers | depends_on_closure(by_number, batch_numbers)
        return render_step_observations(state.step_outputs, numbers=numbers)

    @override
    def _get_prompt_variables(self, state: KleaAgentState, ctx: Any) -> dict:
        """Format prompt with goal, plan, per-step executed tools and observations."""
        self.logger.debug(
            "OperationalEvaluator._get_prompt_variables: entry plan_status=%s steps=%d",
            state.plan.status,
            len(state.plan.step_list),
        )
        goal_text = state.goal.goal or "(none)"
        if state.goal.success_criteria:
            goal_text += f"\nSuccess criteria: {state.goal.success_criteria}"
        plan = state.plan
        batch_numbers = {step.step_number for step in plan.next_batch(MAX_BATCH_STEPS)}
        self.logger.debug(f"{batch_numbers = }")
        variables = {
            "query": state.query,
            "goal": goal_text,
            "plan": plan.render(current_numbers=batch_numbers),
            "executed_tools": self._executed_tools_text(state),
            "observations": self._observations_text(state),
            "recent_tool_failures_block": self._optional_section(
                "Recent tool failures",
                tool_call_errors(state.tool_calls, state.tool_results),
            ),
            "pending_reviews": self._pending_reviews_text(state),
            "validation_feedback_block": self._optional_section(
                "Validation feedback", ctx.validation_feedback
            ),
        }
        self.logger.debug(
            "OperationalEvaluator._get_prompt_variables: evidence goal_chars=%d "
            "observations_chars=%d executed_tools_chars=%d batch_steps=%s",
            len(goal_text),
            len(variables["observations"]),
            len(variables["executed_tools"]),
            sorted(batch_numbers),
        )
        return variables

    @staticmethod
    def _executed_tools_text(state: KleaAgentState) -> str:
        """Render the latest batch's tools grouped by originating step.

        The calls carry their step (``ToolCallSchema.step``), so the flat
        ``state.tool_calls`` list is grouped back into per-step lines
        (ADR-0041).  Returns ``"(none)"`` when no tool ran (for example a
        reasoning-only batch).
        """
        by_step: dict[int, list[str]] = {}
        for call in state.tool_calls:
            by_step.setdefault(call.step, []).append(call.tool)
        return (
            "\n".join(
                f"Step {number}: {', '.join(tools)}"
                for number, tools in sorted(by_step.items())
            )
            or "(none)"
        )

    @staticmethod
    def _pending_reviews_text(state: KleaAgentState) -> str:
        """Render the plan's pending review gates for the readiness judgement.

        Naming the upcoming gate(s) explicitly lets the model decide whether the
        plan produces the evidence each one needs (ADR-0051); ``"(none)"`` when
        the plan has no pending review step.
        """
        reviews = [
            step
            for step in state.plan.step_list
            if step.kind == "review" and step.status == "pending"
        ]
        if not reviews:
            return "(none)"
        return "\n".join(f"Step {step.step_number}: {step.summary}" for step in reviews)

    @staticmethod
    def _upcoming_review(plan: PlanSchema) -> bool:
        """Return True when the next runnable batch is a review gate.

        Read after the judged steps are resolved, so it answers "would the run
        pause at a review next?" -- the condition under which the readiness
        judgement applies.
        """
        batch = plan.next_batch(MAX_BATCH_STEPS)
        return bool(batch) and batch[0].kind == "review"

    @override
    def _validate_result(
        self, result: EvaluationSchema, state: KleaAgentState, ctx: Any
    ) -> str | None:
        """Reject an evaluation that conflicts with the plan's step statuses.

        Completion is goal-authoritative (ADR-0035): ``plan_done`` asserts the
        goal is met and therefore requires every step to be resolved (done or
        skipped); an all-resolved plan with no ``overall`` means the goal was
        never judged.  Either inconsistency is retried once with the reason
        exposed to the prompt as ``validation_feedback``; if the model insists,
        :meth:`_update_state` fails closed.

        :returns: An error description, or ``None`` when consistent.
        """
        self.logger.debug(
            "OperationalEvaluator._validate_result: entry overall=%s evaluations=%d",
            getattr(result, "overall", None),
            len(getattr(result, "evaluations", []) or []),
        )
        if not isinstance(result, EvaluationSchema):
            return None
        plan = state.plan
        by_number = {s.step_number: s for s in plan.step_list}

        errors: list[str] = []
        seen: set[int] = set()
        for verdict in result.evaluations:
            if verdict.step_number not in by_number:
                errors.append(f"step {verdict.step_number} is not in the plan")
            elif verdict.step_number in seen:
                errors.append(f"step {verdict.step_number} was judged twice")
            seen.add(verdict.step_number)

        verdicts = {v.step_number: v.verdict for v in result.evaluations}
        pending_after = [
            s.step_number
            for s in plan.step_list
            if s.status == "pending"
            and verdicts.get(s.step_number) not in ("step_done", "step_skipped")
        ]

        if result.overall == "plan_done":
            if pending_after:
                errors.append(
                    "plan_done requires every step to be done or skipped; "
                    f"still pending: {pending_after} - mark unneeded steps "
                    "step_skipped, or drop plan_done"
                )
            if any(v == "need_replan" for v in verdicts.values()):
                errors.append("plan_done contradicts a need_replan verdict")
        elif result.overall == "" and plan.step_list and not pending_after:
            errors.append(
                "all steps are resolved but no overall was set; judge the goal "
                "and set plan_done or abort"
            )
        self.logger.debug(
            "OperationalEvaluator._validate_result: validate errors=%s",
            errors,
        )
        return "; ".join(errors) if errors else None

    @override
    def _update_state(
        self, result: EvaluationSchema, state: KleaAgentState, ctx: Any
    ) -> dict[str, Any]:
        """Store the verdict and advance the plan (judge only).

        The Evaluator never generates the user-facing answer -- that is a
        separate synthesis stage (``AnswerFromResults``).  Verdicts resolve
        steps: ``step_done`` (met), ``step_skipped`` (not needed),
        ``need_replan`` (failed) and ``step_incomplete`` (still pending).
        ``plan_done`` completes the plan only when no pending step remains;
        otherwise the plan is sent back to the Planner (post-retry fallback).
        """
        self.logger.debug(
            "OperationalEvaluator._update_state: entry overall=%s evaluations=%d "
            "plan_status=%s",
            result.overall,
            len(result.evaluations),
            state.plan.status,
        )
        update: dict[str, Any] = {"evaluation": result}
        plan = state.plan

        # An empty evaluation (for example the node's LLM call failed) must not
        # silently continue the loop: escalate deterministically to a replan for
        # the current step, or abort when there is none.
        self.logger.debug(
            "OperationalEvaluator._update_state: empty_evaluation=%s",
            not result.evaluations and not result.overall,
        )
        if not result.evaluations and result.overall == "":
            current = plan.current_step()
            if current is not None:
                result.evaluations = [
                    StepEvaluation(
                        step_number=current.step_number,
                        verdict="need_replan",
                        reason="evaluation produced no verdict; replanning",
                    )
                ]
            else:
                result.overall = "abort"
                result.reason = "evaluation produced no verdict"

        # --- Per-step semantic budget (deterministic) --------------------
        # Repeated ``step_incomplete`` on the same step escalates that step to a
        # replan rather than looping.
        attempts = dict(state.step_attempt_counts or {})
        by_number = {s.step_number: s for s in plan.step_list}
        replan_reasons: list[str] = []
        for verdict in result.evaluations:
            number = verdict.step_number
            self.logger.debug(
                "OperationalEvaluator._update_state: verdict step=%d verdict=%s",
                number,
                verdict.verdict,
            )
            if verdict.verdict == "step_incomplete":
                attempts[number] = attempts.get(number, 0) + 1
                if attempts[number] >= self.max_step_attempts:
                    self.logger.warning(
                        "Step %d not progressing after %d attempts; replanning",
                        number,
                        attempts[number],
                    )
                    verdict.verdict = "need_replan"
                    verdict.reason = verdict.reason or "step not progressing"
            else:
                attempts.pop(number, None)
            step = by_number.get(number)
            if step is None:
                self.logger.warning(
                    "OperationalEvaluator._update_state: verdict for unknown step "
                    "%d ignored",
                    number,
                )
                continue
            if verdict.verdict == "step_done":
                step.status = "done"
            elif verdict.verdict == "step_skipped":
                step.status = "skipped"
            elif verdict.verdict == "need_replan":
                step.status = "failed"
                replan_reasons.append(verdict.reason or f"step {number} needs revision")
        update["step_attempt_counts"] = attempts
        self.logger.debug(
            f"evaluator verdicts\n"
            f"{ {v.step_number: v.verdict for v in result.evaluations} = }\n"
            f"{replan_reasons = }"
        )

        # --- Determine the plan's routing state (goal-authoritative) -----
        # Completion requires ``plan_done`` (the goal is met) with no pending
        # step left; an unneeded pending step must be judged ``step_skipped``.
        pending = [s for s in plan.step_list if s.status == "pending"]
        self.logger.debug(
            "OperationalEvaluator._update_state: overall branch overall=%s "
            "pending_steps=%s",
            result.overall,
            [s.step_number for s in pending],
        )
        if result.overall == "abort":
            current = plan.current_step()
            if current is not None:
                current.status = "failed"
            plan.status = "aborted"
            # The model judged the goal unreachable; keep its reason so the
            # failure answer explains the real cause.
            update["failure_reason"] = result.reason or "the goal cannot be achieved"
            update["replan_reason"] = ""
        elif replan_reasons:
            plan.status = "in_progress"
            update["replan_reason"] = "; ".join(replan_reasons)
        elif result.overall == "plan_done":
            if not pending:
                plan.status = "completed"
                update["replan_reason"] = ""
            else:
                # Post-retry fallback: the model insists the goal is met but
                # left steps unresolved.  Do not force-close them; send the
                # plan back for revision instead.
                plan.status = "in_progress"
                numbers = ", ".join(str(s.step_number) for s in pending)
                update["replan_reason"] = (
                    f"plan_done with pending step(s) {numbers}; "
                    "resolve them or drop plan_done"
                )
        elif not pending:
            # Post-retry fallback: every step is resolved but the goal was
            # never judged.  The work is done, so complete to the answer.
            plan.status = "completed"
            update["replan_reason"] = ""
        elif not plan.frontier():
            # Pending steps remain but none is runnable (for example a
            # dependency failed): escalate instead of stalling.
            plan.status = "in_progress"
            update["replan_reason"] = (
                "no runnable step remains; the plan needs revision"
            )
        else:
            plan.status = "in_progress"
            # Any non-replan outcome clears the reason: the Evaluator is the
            # last writer before the next action, so a stale failure cannot
            # leak into a later replan.
            update["replan_reason"] = ""

        # --- Review readiness (ADR-0051) ---------------------------------
        # When the batch just judged is the last work before a review gate, the
        # Evaluator checks that the evidence the reviewer needs is present.  If
        # a concrete evidence step is missing, replan to add it rather than
        # firing a gate the user cannot decide on.  The check consumes the
        # Planner's automated-replan budget; at the boundary it stops replanning
        # and lets the gate fire, so a readiness issue can never turn into a
        # failed run.
        self.logger.debug(
            "OperationalEvaluator._update_state: review_readiness=%s "
            "upcoming_review=%s",
            result.review_readiness,
            self._upcoming_review(plan),
        )
        if (
            result.review_readiness == "not_ready"
            and result.overall != "abort"
            and plan.status not in ("completed", "aborted")
            and self._upcoming_review(plan)
        ):
            if plan.automated_plan_revisions < self.max_automated_plan_revisions:
                plan.status = "in_progress"
                update["replan_reason"] = result.review_reason or (
                    "review not ready: add the evidence step(s) the reviewer needs"
                )
                update["failure_reason"] = ""
                self.logger.warning(
                    "Review not ready; replanning to add evidence: %s",
                    update["replan_reason"],
                )
            else:
                self.logger.warning(
                    "Review not ready but the replan budget is exhausted; "
                    "proceeding to the review gate"
                )

        update["plan"] = plan
        self.logger.debug(
            f"evaluator outcome\n{plan.status = }\n"
            f"{update.get('replan_reason') = }\n"
            f"{update.get('failure_reason') = }"
        )

        # Record the verdict in run history so a replan (and summarisation) can
        # see why the plan was sent back.  Keep the schema literals here: this
        # is model-facing history, not the user-facing transcript notice.
        internal_summary = "\n".join(
            f"- step {verdict.step_number} {verdict.verdict} -- {verdict.reason}"
            for verdict in result.evaluations
        )
        if result.overall:
            internal_summary = f"{internal_summary}\n- overall {result.overall}".strip(
                "\n"
            )

        # User-facing notice: human labels, and an overall line derived from
        # the effective plan state (not only the model's raw ``overall``).
        notice_lines = [_notice_step_line(verdict) for verdict in result.evaluations]
        if plan.status == "completed":
            notice_lines.append(f"Overall: {EVALUATION_OVERALL_LABELS['plan_done']}")
        elif plan.status == "aborted":
            notice_lines.append(f"Overall: {EVALUATION_OVERALL_LABELS['abort']}")
        elif update.get("replan_reason") and not any(
            verdict.verdict == "need_replan" for verdict in result.evaluations
        ):
            notice_lines.append("Overall: NEEDS REVISION")
        # no label required since emit_notice adds the node label already
        self._emit_notice("\n".join(notice_lines) or "No verdict")
        update["messages_internal"] = [
            *state.messages_internal,
            AIMessage(content=f"Evaluation: {internal_summary or 'no verdict'}"),
        ]
        self.logger.debug(f"{update = }")
        return update

    @override
    def _get_inspect(
        self, state: KleaAgentState, ctx: LLMNodeContext[Any]
    ) -> NodeStreamData:
        """Return the verdict summary plus prompt and raw/processed output."""
        assert ctx.prompt is not None
        assert ctx.output is not None
        assert ctx.result is not None
        result = ctx.result
        self.logger.debug(
            "OperationalEvaluator._get_inspect: entry result_type=%s",
            type(result).__name__,
        )
        details: dict[str, Any]
        if isinstance(result, EvaluationSchema):
            parts = [f"step {v.step_number}: {v.verdict}" for v in result.evaluations]
            if result.overall:
                parts.append(f"overall: {result.overall}")
            summary = "Verdict: " + (", ".join(parts) or "(none)")
            details = {
                "evaluations": {
                    str(v.step_number): v.model_dump() for v in result.evaluations
                },
                "overall": result.overall,
                "reason": result.reason,
            }
            # Additive retry provenance.  ``_update_state`` keeps a count in
            # ``step_attempt_counts`` only for a step judged
            # ``step_incomplete`` (any other verdict pops it), so a non-zero
            # count marks a step-incomplete retry on the current batch.
            retry_attempts = (ctx.state_updates or {}).get("step_attempt_counts") or {}
            retry_step = next(
                (
                    v.step_number
                    for v in result.evaluations
                    if retry_attempts.get(v.step_number, 0) > 0
                ),
                None,
            )
            if retry_step is not None:
                self.logger.debug(
                    "OperationalEvaluator._get_inspect: retry step=%d attempt=%d/%d",
                    retry_step,
                    retry_attempts[retry_step],
                    self.max_step_attempts,
                )
                details.update(
                    {
                        "kind": "evaluator_retry",
                        "plan_step": retry_step,
                        "attempt": retry_attempts[retry_step],
                        "max_attempts": self.max_step_attempts,
                    }
                )
        else:
            summary = "Evaluation"
            details = {}
        details.update(
            {
                "input_prompt": prompt_value_to_messages(ctx.prompt),
                "unprocessed_output": extract_llm_output_content(ctx.output),
            }
        )
        return NodeStreamData(
            heading="Evaluation",
            summary=summary,
            details=details,
        )

    @override
    def _get_status(
        self, state: KleaAgentState, ctx: LLMNodeContext[Any]
    ) -> NodeStreamData | None:
        """Refresh the live plan section after evaluating a step.

        The plan section is shared (``key="plan"``) between the Planner and the
        Evaluator: the Planner creates it, and the Evaluator -- which sees the
        plan advanced after each tool round -- updates the same pane entry in
        place.  This keeps exactly one live plan section instead of a stale
        Planner copy plus a duplicate Evaluator copy.  The verdict itself is in
        the evaluator's ``inspect`` payload and the final answer.
        """
        plan = state.plan
        self.logger.debug(
            "OperationalEvaluator._get_status: entry plan_status=%s steps=%d",
            plan.status,
            len(plan.step_list),
        )
        goal = state.goal.goal

        return NodeStreamData(
            heading=plan.status_heading(goal=goal),
            summary=f"{len(plan.step_list)} step(s); status={plan.status}",
            display=plan.render(markdown=True),
            key="plan",
            preformatted=True,
            content=plan_content_blocks(plan, goal=goal),
        )

    @override
    def _get_default_error_result(self, ctx: Any) -> EvaluationSchema:
        """Return an empty evaluation; ``_update_state`` escalates to replan."""
        self.logger.error(
            "OperationalEvaluator._get_default_error_result: evaluation failed; "
            "returning empty evaluation so _update_state escalates to a replan"
        )
        return EvaluationSchema()
