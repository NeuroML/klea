#!/usr/bin/env python3
"""
Tests for the general operational evaluator node (ADR-0035/ADR-0041).

File: tests/test_operational_evaluator.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import unittest
from typing import Any, Literal, cast

import pytest
from fastmcp.client.client import CallToolResult
from klea_agent.nodes.operational_evaluator import OperationalEvaluator
from klea_agent.schemas import (
    EvaluationSchema,
    GoalSchema,
    KleaAgentState,
    PlanSchema,
    StepEvaluation,
    StepSchema,
)
from klea_utils.content_blocks import ItemsBlock
from klea_utils.mcp.schemas import ToolCallSchema
from klea_utils.nodes.context import LLMNodeContext
from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate
from mcp.types import TextContent


def _verdict(
    step: int,
    verdict: Literal["step_done", "step_skipped", "step_incomplete", "need_replan"],
    reason: str = "",
) -> EvaluationSchema:
    """Build a single-step evaluation."""
    return EvaluationSchema(
        evaluations=[StepEvaluation(step_number=step, verdict=verdict, reason=reason)]
    )


def _error_result(text: str) -> CallToolResult:
    """Return an error tool result carrying *text*."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structured_content=None,
        meta=None,
        data=None,
        is_error=True,
    )


class TestOperationalEvaluator(unittest.TestCase):
    """Verdict handling: plan advancement only (judge, never generate)."""

    def _evaluator(self) -> OperationalEvaluator:
        return OperationalEvaluator(
            logger=logging.getLogger("test"),
            label="Evaluating",
            llm_models={"chat": object()},
        )

    def _state(self, *, with_plan: bool = True) -> KleaAgentState:
        state = KleaAgentState()
        state.goal = GoalSchema(goal="do x", success_criteria="x is done")
        if with_plan:
            state.plan = PlanSchema(
                step_list=[
                    StepSchema(step_number=1, summary="step one"),
                    StepSchema(step_number=2, summary="step two"),
                ],
            )
        return state

    def _state_with_review(self) -> KleaAgentState:
        """Plan: work (judged) -> review gate -> work after the gate."""
        state = KleaAgentState()
        state.goal = GoalSchema(goal="do x", success_criteria="x is done")
        state.plan = PlanSchema(
            step_list=[
                StepSchema(step_number=1, summary="work"),
                StepSchema(
                    step_number=2,
                    kind="review",
                    summary="Review the change",
                    depends_on=[1],
                ),
                StepSchema(step_number=3, summary="deploy", depends_on=[2]),
            ]
        )
        return state

    def test_step_done_advances_plan_without_answering(self):
        update = self._evaluator()._update_state(
            _verdict(1, "step_done", "ok"), self._state(), LLMNodeContext()
        )
        self.assertNotIn("message_for_user", update)
        plan = update["plan"]
        self.assertEqual(plan.step_list[0].status, "done")
        self.assertEqual(plan.status, "in_progress")
        self.assertEqual(plan.current_step().step_number, 2)

    def test_plan_done_completes_plan_without_answering(self):
        """The Evaluator never writes ``message_for_user`` (that is AnswerFromResults)."""
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="step_done"),
                StepEvaluation(step_number=2, verdict="step_done"),
            ],
            overall="plan_done",
        )
        update = self._evaluator()._update_state(
            result, self._state(), LLMNodeContext()
        )
        self.assertNotIn("message_for_user", update)
        plan = update["plan"]
        self.assertEqual(plan.status, "completed")
        self.assertTrue(all(step.status == "done" for step in plan.step_list))

    def test_need_replan_marks_step_failed_without_answering(self):
        update = self._evaluator()._update_state(
            _verdict(1, "need_replan"), self._state(), LLMNodeContext()
        )
        self.assertNotIn("message_for_user", update)
        self.assertEqual(update["plan"].step_list[0].status, "failed")

    def test_need_replan_sets_replan_reason(self):
        """The verdict reason is carried to the Planner via replan_reason."""
        update = self._evaluator()._update_state(
            _verdict(1, "need_replan", "cannot proceed"),
            self._state(),
            LLMNodeContext(),
        )
        self.assertEqual(update["replan_reason"], "cannot proceed")

    def test_non_replan_verdict_clears_stale_replan_reason(self):
        """A non-replan verdict clears any stale replan reason."""
        state = self._state()
        state.replan_reason = "old failure"
        update = self._evaluator()._update_state(
            _verdict(1, "step_incomplete"), state, LLMNodeContext()
        )
        self.assertEqual(update["replan_reason"], "")

    def test_step_incomplete_keeps_step_pending(self):
        update = self._evaluator()._update_state(
            _verdict(1, "step_incomplete"), self._state(), LLMNodeContext()
        )
        self.assertEqual(update["evaluation"].evaluations[0].verdict, "step_incomplete")
        self.assertEqual(update["plan"].step_list[0].status, "pending")

    def test_plan_done_without_plan(self):
        update = self._evaluator()._update_state(
            EvaluationSchema(overall="plan_done"),
            self._state(with_plan=False),
            LLMNodeContext(),
        )
        self.assertNotIn("message_for_user", update)
        self.assertEqual(update["plan"].status, "completed")

    def test_final_step_done_completes_plan(self):
        """A ``step_done`` on the only step completes the plan."""
        evaluator = self._evaluator()
        state = KleaAgentState()
        state.plan = PlanSchema(
            step_list=[StepSchema(step_number=1, summary="only step")],
        )
        update = evaluator._update_state(
            _verdict(1, "step_done", "looks done"), state, LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "completed")

    def test_step_skipped_marks_step_not_needed(self):
        update = self._evaluator()._update_state(
            _verdict(1, "step_skipped", "not needed"), self._state(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].step_list[0].status, "skipped")
        # Step 2 is still pending, so the plan continues.
        self.assertEqual(update["plan"].status, "in_progress")

    def test_plan_done_with_skipped_steps_completes(self):
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="step_skipped"),
                StepEvaluation(step_number=2, verdict="step_skipped"),
            ],
            overall="plan_done",
        )
        update = self._evaluator()._update_state(
            result, self._state(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "completed")
        self.assertEqual(
            [s.status for s in update["plan"].step_list], ["skipped", "skipped"]
        )

    def test_plan_done_with_pending_steps_replans(self):
        """Post-retry fallback: do not force-close a pending step."""
        update = self._evaluator()._update_state(
            EvaluationSchema(overall="plan_done"), self._state(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertIn("plan_done with pending", update["replan_reason"])

    def test_all_steps_resolved_without_overall_completes(self):
        """Post-retry fallback: the work is done even if the goal was unjudged."""
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="step_done"),
                StepEvaluation(step_number=2, verdict="step_done"),
            ]
        )
        update = self._evaluator()._update_state(
            result, self._state(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "completed")

    def test_validate_plan_done_requires_resolved_steps(self):
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            overall="plan_done",
        )
        error = self._evaluator()._validate_result(
            result, self._state(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        self.assertIn("still pending", error or "")

    def test_validate_plan_done_ok_when_all_resolved(self):
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="step_done"),
                StepEvaluation(step_number=2, verdict="step_skipped"),
            ],
            overall="plan_done",
        )
        self.assertIsNone(
            self._evaluator()._validate_result(result, self._state(), LLMNodeContext())
        )

    def test_validate_requires_overall_when_all_resolved(self):
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="step_done"),
                StepEvaluation(step_number=2, verdict="step_done"),
            ]
        )
        error = self._evaluator()._validate_result(
            result, self._state(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        self.assertIn("no overall", error or "")

    def test_validate_rejects_unknown_step_number(self):
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=9, verdict="step_done")]
        )
        error = self._evaluator()._validate_result(
            result, self._state(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        self.assertIn("step 9 is not in the plan", error or "")

    def test_validate_plan_done_contradicts_need_replan(self):
        result = EvaluationSchema(
            evaluations=[
                StepEvaluation(step_number=1, verdict="need_replan"),
                StepEvaluation(step_number=2, verdict="step_done"),
            ],
            overall="plan_done",
        )
        error = self._evaluator()._validate_result(
            result, self._state(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        self.assertIn("contradicts a need_replan", error or "")

    def test_empty_evaluation_escalates_to_replan(self):
        """A missing verdict (e.g. a failed LLM call) escalates deterministically."""
        evaluator = self._evaluator()
        update = evaluator._update_state(
            evaluator._get_default_error_result(LLMNodeContext()),
            self._state(),
            LLMNodeContext(),
        )
        self.assertEqual(update["evaluation"].evaluations[0].verdict, "need_replan")
        self.assertTrue(update["replan_reason"])

    def test_verdict_recorded_in_messages(self):
        update = self._evaluator()._update_state(
            _verdict(1, "need_replan", "no progress"), self._state(), LLMNodeContext()
        )
        self.assertIn("need_replan", update["messages_internal"][-1].content)
        self.assertIn("no progress", update["messages_internal"][-1].content)

    def test_step_incomplete_escalates_at_attempt_budget(self):
        """Repeated ``step_incomplete`` on a step escalates to a replan."""
        evaluator = self._evaluator()  # max_step_attempts=6
        state = self._state()
        state.step_attempt_counts = {1: 5}
        update = evaluator._update_state(
            _verdict(1, "step_incomplete", "still going"), state, LLMNodeContext()
        )
        self.assertEqual(update["evaluation"].evaluations[0].verdict, "need_replan")
        self.assertEqual(update["plan"].step_list[0].status, "failed")
        self.assertEqual(update["step_attempt_counts"][1], 6)

    def test_progress_clears_step_attempt_budget(self):
        update = self._evaluator()._update_state(
            _verdict(1, "step_done", "done"), self._state(), LLMNodeContext()
        )
        self.assertEqual(update["step_attempt_counts"], {})

    def test_model_abort_uses_its_own_reason(self):
        """A model ``abort`` verdict reports the real cause, not a budget."""
        evaluator = self._evaluator()
        state = self._state()
        update = evaluator._update_state(
            EvaluationSchema(
                overall="abort",
                reason="input file does not exist and may not be created",
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual(update["evaluation"].overall, "abort")
        self.assertEqual(update["plan"].status, "aborted")
        self.assertEqual(
            update["failure_reason"],
            "input file does not exist and may not be created",
        )

    def test_model_abort_without_reason_gets_a_default(self):
        """An empty abort reason still yields an explanation for the answer."""
        evaluator = self._evaluator()
        update = evaluator._update_state(
            EvaluationSchema(overall="abort", reason=""),
            self._state(),
            LLMNodeContext(),
        )
        self.assertEqual(update["failure_reason"], "the goal cannot be achieved")

    def test_prompt_variables_include_criteria(self):
        evaluator = self._evaluator()
        variables = evaluator._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertIn("do x", variables["goal"])
        self.assertIn("x is done", variables["goal"])
        self.assertIn("step one", variables["plan"])
        self.assertIn("success criteria", variables["plan"])
        self.assertIn("[CURRENT]", variables["plan"])

    def test_prompt_variables_include_executed_tools_sentinel(self):
        """The declared ``executed_tools`` input is always rendered."""
        variables = self._evaluator()._get_prompt_variables(
            self._state(), LLMNodeContext()
        )
        self.assertEqual(variables["executed_tools"], "(none)")

    def test_prompt_variables_group_executed_tools_by_step(self):
        """The flat call list is rendered grouped by originating step."""
        state = self._state()
        state.tool_calls = [
            ToolCallSchema(tool="list_files", step=1),
            ToolCallSchema(tool="read_file", step=1),
            ToolCallSchema(tool="write_file", step=2),
        ]
        variables = self._evaluator()._get_prompt_variables(state, LLMNodeContext())
        self.assertEqual(
            variables["executed_tools"],
            "Step 1: list_files, read_file\nStep 2: write_file",
        )

    def test_recent_tool_failures_block_lists_failed_calls(self):
        """The evaluator sees every failed call and its path/URI arguments."""
        state = self._state()
        state.tool_calls = [
            ToolCallSchema(
                tool="web_fetch",
                step=1,
                args={"url": "https://example.com/194021.json", "content": "free"},
            ),
            ToolCallSchema(
                tool="read_file",
                step=2,
                args={"path": "/tmp/a.txt", "old_string": "x" * 50},
            ),
        ]
        state.tool_results = [
            _error_result("HTTP 404"),
            _error_result("permission denied"),
        ]

        evaluator = self._evaluator()
        variables = evaluator._get_prompt_variables(state, LLMNodeContext())
        block = variables["recent_tool_failures_block"]

        self.assertIn("Recent tool failures", block)
        self.assertIn("https://example.com/194021.json", block)
        self.assertIn("/tmp/a.txt", block)
        self.assertIn("HTTP 404", block)
        self.assertIn("permission denied", block)
        self.assertNotIn("free", block)
        self.assertNotIn("old_string", block)

        template = ChatPromptTemplate(
            [("human", evaluator._load_prompt_file("OperationalEvaluator_user"))]
        )
        text = template.format_messages(**variables)[0].content
        self.assertIn("Recent tool failures", text)
        self.assertIn("HTTP 404", text)

    def test_recent_tool_failures_block_omitted_when_clean(self):
        """The conditional block is omitted entirely when no call failed."""
        evaluator = self._evaluator()
        variables = evaluator._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertEqual(variables["recent_tool_failures_block"], "")

        template = ChatPromptTemplate(
            [("human", evaluator._load_prompt_file("OperationalEvaluator_user"))]
        )
        text = template.format_messages(**variables)[0].content
        self.assertNotIn("Recent tool failures", text)

    def _inspect_context(
        self,
        result: EvaluationSchema,
        counts: dict[int, int],
    ) -> LLMNodeContext:
        """Build a context carrying *result* and the retry attempt counts."""
        prompt = ChatPromptTemplate([("human", "Evaluate the step")]).format_prompt()
        return LLMNodeContext(
            prompt=prompt,
            output={"raw": AIMessage(content="{}")},
            result=result,
            state_updates={"step_attempt_counts": counts},
        )

    def test_inspect_flags_first_retry(self):
        """A step-incomplete retry exposes its provenance in the inspect data."""
        evaluator = self._evaluator()
        ctx = self._inspect_context(
            _verdict(1, "step_incomplete", "still going"), {1: 1}
        )
        details = evaluator._get_inspect(self._state(), ctx).details

        self.assertEqual(details["kind"], "evaluator_retry")
        self.assertEqual(details["plan_step"], 1)
        self.assertEqual(details["attempt"], 1)
        self.assertEqual(details["max_attempts"], evaluator.max_step_attempts)
        # The pre-existing inspect keys are still present.
        self.assertIn("evaluations", details)
        self.assertIn("overall", details)
        self.assertIn("reason", details)

    def test_inspect_reports_escalated_attempt(self):
        """The retry details report the attempt that escalated to a replan."""
        evaluator = self._evaluator()
        ctx = self._inspect_context(
            _verdict(1, "step_incomplete", "still going"), {1: 6}
        )
        details = evaluator._get_inspect(self._state(), ctx).details

        self.assertEqual(details["kind"], "evaluator_retry")
        self.assertEqual(details["plan_step"], 1)
        self.assertEqual(details["attempt"], 6)
        self.assertEqual(details["max_attempts"], evaluator.max_step_attempts)

    def test_inspect_omits_retry_details_on_pass(self):
        """A passing verdict carries no retry provenance."""
        evaluator = self._evaluator()
        ctx = self._inspect_context(_verdict(1, "step_done", "done"), {})
        details = evaluator._get_inspect(self._state(), ctx).details

        for key in ("kind", "plan_step", "attempt", "max_attempts"):
            self.assertNotIn(key, details)
        self.assertIn("evaluations", details)
        self.assertIn("overall", details)
        self.assertIn("reason", details)

    def test_review_readiness_not_ready_replans(self):
        """A missing evidence step before a gate sends the plan back."""
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            review_readiness="not_ready",
            review_reason="add a step that produces the diff",
        )
        update = self._evaluator()._update_state(
            result, self._state_with_review(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(update["replan_reason"], "add a step that produces the diff")

    def test_review_readiness_not_ready_without_reason_gets_default(self):
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            review_readiness="not_ready",
        )
        update = self._evaluator()._update_state(
            result, self._state_with_review(), LLMNodeContext()
        )
        self.assertIn("review not ready", update["replan_reason"])

    def test_review_readiness_ready_proceeds_to_the_gate(self):
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            review_readiness="ready",
        )
        update = self._evaluator()._update_state(
            result, self._state_with_review(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(update["replan_reason"], "")

    def test_review_readiness_ignored_when_review_is_not_next(self):
        """The judgement only applies when the next runnable batch is a gate."""
        state = KleaAgentState()
        state.goal = GoalSchema(goal="do x")
        state.plan = PlanSchema(
            step_list=[
                StepSchema(step_number=1, summary="work"),
                StepSchema(step_number=2, summary="more work"),
                StepSchema(
                    step_number=3,
                    kind="review",
                    summary="Review",
                    depends_on=[2],
                ),
                StepSchema(step_number=4, summary="deploy", depends_on=[3]),
            ]
        )
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            review_readiness="not_ready",
            review_reason="missing",
        )
        update = self._evaluator()._update_state(result, state, LLMNodeContext())
        self.assertEqual(update["replan_reason"], "")

    def test_review_readiness_budget_exhausted_proceeds_to_the_gate(self):
        """At the replan boundary the gate fires instead of failing the run."""
        state = self._state_with_review()
        state.plan.automated_plan_revisions = 8  # the evaluator's default cap
        result = EvaluationSchema(
            evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
            review_readiness="not_ready",
            review_reason="add a diff step",
        )
        update = self._evaluator()._update_state(result, state, LLMNodeContext())
        self.assertEqual(update["replan_reason"], "")
        self.assertEqual(update["plan"].status, "in_progress")

    def test_prompt_variables_include_pending_reviews(self):
        variables = self._evaluator()._get_prompt_variables(
            self._state_with_review(), LLMNodeContext()
        )
        self.assertIn("Review the change", variables["pending_reviews"])

    def test_prompt_variables_pending_reviews_sentinel(self):
        variables = self._evaluator()._get_prompt_variables(
            self._state(), LLMNodeContext()
        )
        self.assertEqual(variables["pending_reviews"], "(none)")

    def test_user_prompt_renders_pending_reviews_section(self):
        evaluator = self._evaluator()
        variables = evaluator._get_prompt_variables(
            self._state_with_review(), LLMNodeContext()
        )
        template = ChatPromptTemplate(
            [("human", evaluator._load_prompt_file("OperationalEvaluator_user"))]
        )
        text = template.format_messages(**variables)[0].content
        self.assertIn("Pending review steps", text)
        self.assertIn("Review the change", text)

    def test_status_refreshes_live_plan_section(self):
        """The Evaluator updates the Planner's plan section in place."""
        evaluator = self._evaluator()
        status = evaluator._get_status(self._state(), LLMNodeContext())
        assert status is not None
        state = self._state()
        self.assertEqual(
            status.heading, state.plan.status_heading(goal=state.goal.goal)
        )
        self.assertEqual(status.key, "plan")
        self.assertTrue(status.preformatted)
        self.assertIn("2 step(s)", status.summary)
        self.assertTrue(status.display)
        state = self._state()
        _content = status.content
        assert _content is not None
        # Heading-only goal: the body is the single items block.
        self.assertEqual(len(_content), 1)
        block = cast(ItemsBlock, _content[0])
        self.assertEqual(block.kind, "items")
        steps = state.plan.step_list
        self.assertEqual(len(block.items), len(steps))
        for step, item in zip(steps, block.items):
            self.assertEqual(
                item.text, f"Step {step.step_number}/{len(steps)}: {step.summary}"
            )
            if step.status == "done":
                self.assertEqual(item.role, "ok")
            elif step.status == "failed":
                self.assertEqual(item.role, "error")
            elif step.status == "skipped":
                self.assertEqual(item.role, "plain")
            else:
                self.assertIn(item.role, {"current", "pending"})
        self.assertLessEqual(
            sum(1 for item in block.items if item.role == "current"), 1
        )


if __name__ == "__main__":
    unittest.main()


def test_update_state_emits_a_progress_notice():
    """The evaluator's concise verdict is surfaced to the chat transcript."""
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append

    evaluator._update_state(
        _verdict(1, "step_done", "the file was read"),
        TestOperationalEvaluator()._state(),
        LLMNodeContext(),
    )

    notice = next(event for event in events if event.get("type") == "notice")
    assert notice["data"]["summary"] == "Step 1: DONE - the file was read"
    assert notice["data"]["details"]["kind"] == "progress"


@pytest.mark.parametrize(
    ("verdict", "label"),
    [
        ("step_done", "DONE"),
        ("step_skipped", "SKIPPED"),
        ("step_incomplete", "INCOMPLETE"),
        ("need_replan", "NEEDS REVISION"),
    ],
)
def test_notice_uses_human_step_labels(verdict, label):
    """User-facing notices never expose the schema verdict literals."""
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append

    update = evaluator._update_state(
        _verdict(1, verdict, "because"),
        TestOperationalEvaluator()._state(),
        LLMNodeContext(),
    )

    notice = next(event for event in events if event.get("type") == "notice")
    summary = notice["data"]["summary"]
    assert summary.startswith(f"Step 1: {label}")
    assert verdict not in summary
    # Model-facing history keeps the raw verdict for later replanning.
    assert verdict in update["messages_internal"][-1].content


def test_notice_overall_plan_complete():
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append
    result = EvaluationSchema(
        evaluations=[
            StepEvaluation(step_number=1, verdict="step_done"),
            StepEvaluation(step_number=2, verdict="step_done"),
        ],
        overall="plan_done",
    )

    update = evaluator._update_state(
        result, TestOperationalEvaluator()._state(), LLMNodeContext()
    )

    summary = next(e for e in events if e.get("type") == "notice")["data"]["summary"]
    assert "Overall: PLAN COMPLETE" in summary
    assert "plan_done" not in summary
    assert "overall plan_done" in update["messages_internal"][-1].content


def test_notice_overall_cannot_complete():
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append

    evaluator._update_state(
        EvaluationSchema(overall="abort", reason="not possible"),
        TestOperationalEvaluator()._state(),
        LLMNodeContext(),
    )

    summary = next(e for e in events if e.get("type") == "notice")["data"]["summary"]
    assert summary == "Overall: CANNOT COMPLETE"


def test_notice_completes_when_all_steps_resolved_without_overall():
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append
    result = EvaluationSchema(
        evaluations=[
            StepEvaluation(step_number=1, verdict="step_done"),
            StepEvaluation(step_number=2, verdict="step_done"),
        ]
    )

    evaluator._update_state(
        result, TestOperationalEvaluator()._state(), LLMNodeContext()
    )

    summary = next(e for e in events if e.get("type") == "notice")["data"]["summary"]
    assert "Overall: PLAN COMPLETE" in summary


def test_notice_plan_done_with_pending_steps_says_needs_revision():
    evaluator = TestOperationalEvaluator()._evaluator()
    events: list[dict] = []
    cast(Any, evaluator).write_custom_stream = events.append
    result = EvaluationSchema(
        evaluations=[StepEvaluation(step_number=1, verdict="step_done")],
        overall="plan_done",
    )

    evaluator._update_state(
        result, TestOperationalEvaluator()._state(), LLMNodeContext()
    )

    summary = next(e for e in events if e.get("type") == "notice")["data"]["summary"]
    assert "Overall: NEEDS REVISION" in summary
    assert "PLAN COMPLETE" not in summary
