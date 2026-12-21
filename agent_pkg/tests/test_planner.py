#!/usr/bin/env python3
"""
Tests for the agent Planner node.

File: tests/test_planner.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
import unittest
from typing import Any, cast

from klea_agent.nodes.planner import Planner
from klea_agent.schemas import (
    ContinuationEvidence,
    EvaluationSchema,
    GoalSchema,
    KleaAgentState,
    PlannerOutput,
    PlannerPlanSchema,
    PlanRevision,
    PlanSchema,
    RouteSchema,
    StepSchema,
)
from klea_utils.content_blocks import ItemsBlock
from klea_utils.mcp.schemas import ToolCallSchema, ToolInfo
from klea_utils.nodes.context import LLMNodeContext


class TestPlannerState(unittest.TestCase):
    """Planner state updates: goal lock, plan, failure."""

    def _planner(self) -> Planner:
        return Planner(
            logger=logging.getLogger("test"),
            label="Planning",
            llm_models={"plan": object()},
            tools_info={"code": {"read_file": ToolInfo(read_only=True)}},
        )

    def test_plan_writes_goal_and_in_progress(self):
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="g", success_criteria="c"),
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="read the model file",
                            success_criteria="file content is available",
                            suggested_tools=["read_file"],
                        )
                    ]
                ),
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        self.assertEqual(update["goal"].goal, "g")
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(
            update["plan"].step_list[0].success_criteria, "file content is available"
        )

    def test_goal_is_locked_once_set(self):
        """A replan cannot move the fixed goal (ADR-0035)."""
        state = KleaAgentState(goal=GoalSchema(goal="fixed", success_criteria="c"))
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="different"),
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                ),
            ),
            state,
            LLMNodeContext(),
        )
        self.assertNotIn("goal", update)
        self.assertEqual(update["plan"].status, "in_progress")

    @staticmethod
    def _valid_plan() -> PlannerPlanSchema:
        return PlannerPlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="read the model file",
                    suggested_tools=["read_file"],
                )
            ]
        )

    def test_new_goal_emits_a_notice(self):
        """The user sees the fixed goal and its success criteria."""
        planner = self._planner()
        events: list[dict] = []
        cast(Any, planner).write_custom_stream = events.append

        planner._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="g", success_criteria="c"),
                plan=self._valid_plan(),
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )

        notices = [event for event in events if event.get("type") == "notice"]
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0]["data"]["summary"], "Goal: g\nSuccess criteria: c")
        self.assertEqual(notices[0]["data"]["details"]["kind"], "progress")

    def test_goal_notice_omits_empty_criteria(self):
        planner = self._planner()
        events: list[dict] = []
        cast(Any, planner).write_custom_stream = events.append

        planner._update_state(
            PlannerOutput(goal=GoalSchema(goal="g"), plan=self._valid_plan()),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )

        notices = [event for event in events if event.get("type") == "notice"]
        self.assertEqual(notices[0]["data"]["summary"], "Goal: g")

    def test_locked_goal_does_not_emit_another_notice(self):
        planner = self._planner()
        events: list[dict] = []
        cast(Any, planner).write_custom_stream = events.append
        state = KleaAgentState(goal=GoalSchema(goal="fixed"))

        planner._update_state(
            PlannerOutput(goal=GoalSchema(goal="different"), plan=self._valid_plan()),
            state,
            LLMNodeContext(),
        )

        self.assertEqual([e for e in events if e.get("type") == "notice"], [])

    def test_unplannable_does_not_emit_a_goal_notice(self):
        planner = self._planner()
        events: list[dict] = []
        cast(Any, planner).write_custom_stream = events.append

        planner._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(status="unplannable"),
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )

        self.assertEqual([e for e in events if e.get("type") == "notice"], [])

    def test_empty_plan_is_unplannable(self):
        update = self._planner()._update_state(
            PlannerOutput(), KleaAgentState(), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "unplannable")
        self.assertIn("failure_reason", update)

    def test_chat_writes_status_without_goal_or_messages(self):
        """A chat status is a route signal, not a task plan (ADR-0035)."""
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="ignored"),
                plan=PlannerPlanSchema(status="chat"),
                reason="this is a conversational follow-up",
            ),
            KleaAgentState(query="what did you mean by that?"),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "chat")
        self.assertEqual(update["plan"].step_list, [])
        self.assertNotIn("goal", update)
        self.assertNotIn("failure_reason", update)
        self.assertNotIn("messages", update)

    def test_chat_with_steps_fails_closed(self):
        """A contradictory chat+steps result must not silently drop work."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    status="chat",
                    step_list=[
                        StepSchema(summary="do work", suggested_tools=["read_file"])
                    ],
                )
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "unplannable")
        self.assertIn("chat status with steps", update["failure_reason"])

    def test_model_plan_statuses_are_used_verbatim(self):
        """Design A: the Planner's per-step statuses are not mutated.

        Code no longer re-applies completion markers by matching step numbers
        across plans; the model returns the complete plan and owns its state.
        """
        state = KleaAgentState(
            plan=PlanSchema(
                step_list=[
                    StepSchema(step_number=1, status="done"),
                    StepSchema(step_number=2),
                ],
                status="in_progress",
            )
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="a",
                            suggested_tools=["read_file"],
                            status="done",
                        ),
                        StepSchema(
                            step_number=2,
                            summary="b",
                            suggested_tools=["read_file"],
                        ),
                    ],
                )
            ),
            state,
            LLMNodeContext(),
        )
        plan = update["plan"]
        self.assertEqual(plan.step_list[0].status, "done")
        self.assertEqual(plan.step_list[1].status, "pending")
        self.assertEqual(plan.current_step().step_number, 2)

    def test_renumbered_plan_is_not_force_marked_done(self):
        """A renumbered fresh plan keeps the model's pending status.

        Previously the old done step ``1`` collided with a renumbered new
        step ``1`` and was wrongly forced ``done`` (leaving no current step).
        """
        from klea_agent.schemas import StepOutput

        state = KleaAgentState(
            plan=PlanSchema(
                step_list=[
                    StepSchema(step_number=1, status="done"),
                    StepSchema(step_number=2, status="done"),
                    StepSchema(step_number=3),
                ],
                status="in_progress",
            ),
            step_outputs={1: [StepOutput(result="old step 1 payload")]},
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="new",
                            suggested_tools=["read_file"],
                        ),
                        StepSchema(
                            step_number=2,
                            summary="dependent",
                            suggested_tools=["read_file"],
                            depends_on=[1],
                        ),
                    ],
                )
            ),
            state,
            LLMNodeContext(),
        )
        plan = update["plan"]
        self.assertEqual(plan.step_list[0].status, "pending")
        self.assertEqual(plan.current_step().step_number, 1)
        # Step 1 is inside the pending frontier's closure, but the prior step 1
        # names no tools while the new one does: the identity guard rejects it.
        self.assertEqual(update["step_outputs"], {})

    def test_validate_result_rejects_dangling_dependency(self):
        planner = self._planner()
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[
                    StepSchema(
                        step_number=1,
                        suggested_tools=["read_file"],
                        depends_on=[2],
                    )
                ],
            )
        )
        error = planner._validate_result(output, KleaAgentState(), LLMNodeContext())
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("depends on 2", error)

    def test_validate_result_rejects_forward_dependency(self):
        planner = self._planner()
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[
                    StepSchema(
                        step_number=1,
                        suggested_tools=["read_file"],
                        depends_on=[2],
                    ),
                    StepSchema(step_number=2, suggested_tools=["read_file"]),
                ],
            )
        )
        error = planner._validate_result(output, KleaAgentState(), LLMNodeContext())
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("earlier", error)

    def test_validate_result_accepts_a_consistent_plan(self):
        planner = self._planner()
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[
                    StepSchema(
                        step_number=1,
                        suggested_tools=["read_file"],
                        status="done",
                    ),
                    StepSchema(
                        step_number=2,
                        suggested_tools=["read_file"],
                        depends_on=[1],
                    ),
                ],
            )
        )
        self.assertIsNone(
            planner._validate_result(output, KleaAgentState(), LLMNodeContext())
        )

    def test_review_step_keeps_in_progress(self):
        """A plan reviewed via a review step stays runnable (ADR-0051)."""
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(summary="Review the plan", kind="review"),
                        StepSchema(
                            step_number=2,
                            summary="s",
                            suggested_tools=["read_file"],
                            depends_on=[1],
                        ),
                    ],
                    status="in_progress",
                ),
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(update["plan"].step_list[0].kind, "review")
        self.assertEqual(update["plan"].step_list[0].summary, "Review the plan")

    def test_review_step_must_describe_and_name_no_tools(self):
        """A review step needs a summary and must not name tools."""
        errors = self._planner()._validate_result(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(kind="review", suggested_tools=["read_file"])]
                ),
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertIsNotNone(errors)
        self.assertIn("review step", errors or "")

    def test_review_step_must_gate_pending_work(self):
        """A trailing review (no pending work after it) is rejected."""
        errors = self._planner()._validate_result(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="fetch",
                            suggested_tools=["read_file"],
                            status="done",
                        ),
                        StepSchema(
                            step_number=2,
                            summary="Review the plan",
                            kind="review",
                            depends_on=[1],
                        ),
                    ],
                    status="in_progress",
                ),
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertIsNotNone(errors)
        self.assertIn("no pending work after it", errors or "")
        self.assertIn("present it as the answer", errors or "")

    def test_review_step_with_work_after_is_accepted(self):
        """A review that gates a pending step is valid."""
        error = self._planner()._validate_result(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="Review the plan",
                            kind="review",
                        ),
                        StepSchema(
                            step_number=2,
                            summary="s",
                            suggested_tools=["read_file"],
                            depends_on=[1],
                        ),
                    ],
                    status="in_progress",
                ),
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertIsNone(error)

    def test_human_feedback_is_consumed(self):
        """Review feedback is cleared once the Planner has read it."""
        state = KleaAgentState(
            human_feedback="looks good, proceed",
            plan=PlanSchema(step_list=[StepSchema(summary="s")], status="in_progress"),
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])],
                    status="in_progress",
                )
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual(update["human_feedback"], "")
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(update["plan"].human_feedback_rounds, 1)

    def test_human_input_is_exposed_and_consumed(self):
        """needs_input answers reach the prompt, then are cleared and not
        counted as a review round."""
        state = KleaAgentState(
            human_input={1: ["models/cell.nml"]},
            plan=PlanSchema(
                status="needs_input",
                step_list=[StepSchema(step_number=1, needs_input=["which file?"])],
            ),
        )
        planner = self._planner()

        variables = planner._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("## User input", variables["feedback_block"])
        self.assertIn("models/cell.nml", variables["feedback_block"])

        update = planner._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])],
                    status="in_progress",
                )
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual(update["human_input"], {})
        self.assertEqual(update["plan"].human_feedback_rounds, 0)
        self.assertEqual(update["plan"].automated_plan_revisions, 0)

    def test_previous_work_is_rendered_only_for_continue(self):
        state = KleaAgentState(
            query="ok, implement",
            route=RouteSchema(route="continue"),
            continuation_evidence=ContinuationEvidence(
                goal="old goal", final_answer="the old plan"
            ),
        )

        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())

        assert (
            "## Previous work (evidence for this continuation)"
            in variables["previous_work"]
        )
        assert "the old plan" in variables["previous_work"]

        state.route = RouteSchema(route="task")
        assert (
            self._planner()._get_prompt_variables(state, LLMNodeContext())[
                "previous_work"
            ]
            == ""
        )

    def test_continuation_can_replace_the_goal(self):
        state = KleaAgentState(
            route=RouteSchema(route="continue"),
            continuation_evidence=ContinuationEvidence(goal="old goal"),
        )
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="implement the plan", success_criteria="done"),
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])],
                    status="in_progress",
                ),
            ),
            state,
            LLMNodeContext(),
        )

        assert update["goal"].goal == "implement the plan"
        assert update["plan"].status == "in_progress"

    def test_replan_reason_is_exposed(self):
        """The unified replan reason reaches the Planner on a replan."""
        state = KleaAgentState(replan_reason="no progress")
        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("## Replan reason", variables["feedback_block"])
        self.assertIn("no progress", variables["feedback_block"])

    def test_replan_reason_is_derived_for_a_blocked_pending_step(self):
        """A failed step blocking pending work yields a derived replan reason."""
        state = KleaAgentState(
            plan=PlanSchema(
                status="in_progress",
                step_list=[
                    StepSchema(
                        step_number=1,
                        summary="s",
                        suggested_tools=["read_file"],
                        status="failed",
                    ),
                    StepSchema(
                        step_number=2,
                        summary="t",
                        suggested_tools=["read_file"],
                        depends_on=[1],
                    ),
                ],
            )
        )
        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("## Replan reason", variables["feedback_block"])
        self.assertIn(
            "Step 1 failed and blocks pending step(s) 2", variables["feedback_block"]
        )

    def test_feedback_block_is_empty_by_default(self):
        """No conditional feedback means no feedback section at all."""
        variables = self._planner()._get_prompt_variables(
            KleaAgentState(), LLMNodeContext()
        )
        self.assertEqual(variables["feedback_block"], "")

    def test_previous_plans_block_is_empty_by_default(self):
        variables = self._planner()._get_prompt_variables(
            KleaAgentState(), LLMNodeContext()
        )
        self.assertEqual(variables["previous_plans_block"], "")

    def test_previous_plans_block_renders_versions_and_reasons(self):
        state = KleaAgentState(
            plan=PlanSchema(
                step_list=[StepSchema(summary="current approach")],
                plan_version=2,
            ),
            plan_history=[
                PlanRevision(
                    version=1,
                    steps=[
                        StepSchema(
                            step_number=1,
                            summary="old approach",
                            suggested_tools=["read_file"],
                        )
                    ],
                    abandoned_reason="tool failed",
                )
            ],
        )
        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())
        block = variables["previous_plans_block"]
        self.assertIn("## Previous plan versions (abandoned)", block)
        self.assertIn("Plan version 1", block)
        self.assertIn("tool failed", block)
        self.assertIn("old approach", block)
        self.assertNotIn("current approach", block)
        self.assertIn("current approach", variables["plan"])

    def test_previous_plans_block_is_bounded_to_nine(self):
        history = [
            PlanRevision(version=index, abandoned_reason=f"reason {index}")
            for index in range(1, 13)
        ]
        state = KleaAgentState(plan_history=history)
        block = self._planner()._get_prompt_variables(state, LLMNodeContext())[
            "previous_plans_block"
        ]
        versions = [
            line for line in block.splitlines() if line.startswith("### Plan version ")
        ]
        self.assertEqual(
            versions, [f"### Plan version {index}" for index in range(4, 13)]
        )

    def test_discovery_is_rendered(self):
        """Project context (AGENTS.md) is rendered into the prompt variable."""
        state = KleaAgentState()
        state.discovery_persistent.upsert("AGENTS.md", "use uv")
        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("### AGENTS.md", variables["discovery"])
        self.assertIn("use uv", variables["discovery"])

    def test_corpus_coverage_is_rendered_when_present(self):
        """Corpus coverage renders as one section with instructions and payload."""
        state = KleaAgentState()
        state.corpus_coverage = "### papers\nDescription: Peer-reviewed papers"
        variables = self._planner()._get_prompt_variables(state, LLMNodeContext())

        block = variables["corpus_coverage_block"]
        self.assertIn("## Corpus coverage", block)
        self.assertIn(self._planner().CORPUS_COVERAGE_INSTRUCTIONS, block)
        self.assertIn("`Retrieving evidence` node grounds", block)
        self.assertIn("not retrieved evidence itself", block)
        self.assertIn("coverage is unknown", block)
        self.assertIn("### papers", block)
        self.assertIn("Description: Peer-reviewed papers", block)

    def test_corpus_coverage_section_is_omitted_when_empty(self):
        """An empty corpus coverage field omits heading and instructions."""
        variables = self._planner()._get_prompt_variables(
            KleaAgentState(), LLMNodeContext()
        )

        block = variables["corpus_coverage_block"]
        self.assertEqual(block, "")
        self.assertNotIn("Corpus coverage", block)
        self.assertNotIn("Retrieving evidence", block)
        self.assertNotIn("corpus-discovery", block)
        self.assertNotIn("grounded", block)

    def test_update_state_clears_replan_reason(self):
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(replan_reason="tool failed"),
            LLMNodeContext(),
        )
        self.assertEqual(update["replan_reason"], "")

    def test_automated_replan_records_prior_plan(self):
        """The superseded runnable plan is kept with its replan reason."""
        prior = PlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="read the old file",
                    suggested_tools=["read_file"],
                )
            ],
            status="in_progress",
            plan_version=1,
            automated_plan_revisions=1,
        )
        state = KleaAgentState(
            plan=prior,
            replan_reason="tool failed",
            evaluation=EvaluationSchema(overall="abort"),
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual(len(update["plan_history"]), 1)
        self.assertEqual(update["plan_history"][0].version, 1)
        self.assertEqual(update["plan_history"][0].abandoned_reason, "tool failed")
        self.assertEqual(
            update["plan_history"][0].steps[0].summary, "read the old file"
        )
        self.assertEqual(update["evaluation"], EvaluationSchema())

    def test_review_revision_records_prior_plan_with_human_reason(self):
        state = KleaAgentState(
            human_feedback="please revise step 1",
            plan=PlanSchema(
                step_list=[StepSchema(summary="s")],
                status="in_progress",
                plan_version=1,
            ),
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual(
            update["plan_history"][0].abandoned_reason,
            "Human review: please revise step 1",
        )

    def test_needs_input_draft_is_not_recorded_as_a_failed_plan(self):
        """A blocked draft is a pause, not an approach that failed."""
        prior = PlanSchema(
            status="needs_input",
            plan_version=2,
            step_list=[StepSchema(step_number=1, needs_input=["which file?"])],
        )
        state = KleaAgentState(
            plan=prior,
            plan_history=[PlanRevision(version=1, abandoned_reason="old")],
            human_input={1: ["models/cell.nml"]},
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            state,
            LLMNodeContext(),
        )
        self.assertEqual([item.version for item in update["plan_history"]], [1])

    def test_plan_history_is_fifo_capped(self):
        prior = PlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="latest attempt",
                    suggested_tools=["read_file"],
                )
            ],
            status="in_progress",
            plan_version=10,
        )
        history = [PlanRevision(version=index) for index in range(1, 10)]
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(plan=prior, plan_history=history),
            LLMNodeContext(),
        )
        self.assertEqual(
            [item.version for item in update["plan_history"]],
            list(range(2, 11)),
        )

    def test_first_plan_clears_stale_evaluation(self):
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(evaluation=EvaluationSchema(overall="abort")),
            LLMNodeContext(),
        )
        self.assertEqual(update["evaluation"], EvaluationSchema())

    def test_plan_write_resets_binding_calls(self):
        """A new plan invalidates any calls bound for the previous one."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(binding_calls=[ToolCallSchema(tool="read_file", step=1)]),
            LLMNodeContext(),
        )
        self.assertEqual(update["binding_calls"], [])

    def test_replan_retains_dependency_step_outputs(self):
        """A replan keeps the observations the revised plan still needs."""
        from klea_agent.schemas import StepOutput

        entry = StepOutput(result="prior read result")
        prior = PlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="read",
                    suggested_tools=["read_file"],
                    status="done",
                )
            ],
            status="in_progress",
            plan_version=1,
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="read",
                            suggested_tools=["read_file"],
                            status="done",
                        ),
                        StepSchema(
                            step_number=2,
                            summary="combine",
                            suggested_tools=["read_file"],
                            depends_on=[1],
                        ),
                    ]
                )
            ),
            KleaAgentState(plan=prior, step_outputs={1: [entry]}),
            LLMNodeContext(),
        )
        self.assertEqual(set(update["step_outputs"]), {1})
        self.assertEqual(update["step_outputs"][1], [entry])

    def test_blocked_plan_retains_dependency_step_outputs(self):
        """The needs_input branch retains the dependency's observation too."""
        from klea_agent.schemas import StepOutput

        entry = StepOutput(result="prior read result")
        prior = PlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="read",
                    suggested_tools=["read_file"],
                    status="done",
                )
            ],
            status="in_progress",
            plan_version=1,
        )
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            step_number=1,
                            summary="read",
                            suggested_tools=["read_file"],
                            status="done",
                        ),
                        StepSchema(
                            step_number=2,
                            summary="deploy",
                            depends_on=[1],
                            needs_input=["which env?"],
                        ),
                    ]
                )
            ),
            KleaAgentState(plan=prior, step_outputs={1: [entry]}),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "needs_input")
        self.assertEqual(set(update["step_outputs"]), {1})
        self.assertEqual(update["step_outputs"][1], [entry])

    def test_plan_recorded_in_internal_history(self):
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        self.assertEqual(len(update["messages_internal"]), 1)
        self.assertIn("Plan (in_progress)", update["messages_internal"][0].content)

    def test_revision_budget_exhausted_asks_for_guidance(self):
        """Budget exhaustion pauses for guidance and keeps the old steps."""
        planner = Planner(
            logger=logging.getLogger("test"),
            label="Planning",
            llm_models={"plan": object()},
            max_automated_plan_revisions=2,
        )
        prior_step = StepSchema(
            step_number=1, summary="s", suggested_tools=["read_file"]
        )
        update = planner._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(
                plan=PlanSchema(
                    step_list=[prior_step],
                    plan_version=3,
                    automated_plan_revisions=2,
                ),
                replan_reason="tool failed",
            ),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "needs_input")
        self.assertEqual(update["plan"].automated_plan_revisions, 3)
        self.assertEqual(update["plan"].step_list[0].summary, "s")
        guidance = update["plan"].step_list[-1]
        self.assertEqual(guidance.summary, "Provide guidance to continue")
        self.assertIn("automated replan budget", guidance.needs_input[0])
        self.assertIn("tool failed", guidance.needs_input[0])
        self.assertIn("plan versions", guidance.needs_input[0].lower())
        self.assertNotIn("failure_reason", update)
        self.assertEqual(update["replan_reason"], "")

    def test_validation_failure_preserves_prior_plan(self):
        """A rejected invalid plan keeps the previous plan visible."""
        planner = self._planner()
        prior = PlanSchema(
            step_list=[StepSchema(step_number=1, summary="existing step")],
            plan_version=2,
        )
        ctx = LLMNodeContext()
        ctx.validation_feedback = "invalid plan"

        update = planner._update_state(PlannerOutput(), KleaAgentState(plan=prior), ctx)

        self.assertEqual(update["plan"].status, "unplannable")
        self.assertEqual(update["plan"].step_list[0].summary, "existing step")
        self.assertIn("plan validation failed", update["failure_reason"])

    def test_explicit_unplannable_preserves_prior_plan(self):
        """A Planner-decided impossible task keeps the previous plan visible."""
        prior = PlanSchema(
            step_list=[StepSchema(step_number=1, summary="existing step")],
            plan_version=2,
        )

        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(status="unplannable"), reason="impossible"
            ),
            KleaAgentState(plan=prior),
            LLMNodeContext(),
        )

        self.assertEqual(update["plan"].status, "unplannable")
        self.assertEqual(update["plan"].step_list[0].summary, "existing step")
        self.assertEqual(update["failure_reason"], "impossible")

    def test_first_plan_does_not_count_as_revision(self):
        """The initial plan (entry status not_started) resets the counter."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].plan_version, 1)
        self.assertEqual(update["plan"].automated_plan_revisions, 0)

    def test_guidance_reentry_resets_revision_counter(self):
        """Human guidance after budget exhaustion resets the replan budget."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(
                plan=PlanSchema(
                    step_list=[StepSchema(step_number=1, summary="blocked")],
                    status="needs_input",
                    automated_plan_revisions=3,
                ),
                human_input={1: ["use a different approach"]},
            ),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(update["plan"].automated_plan_revisions, 0)

    def test_human_review_resets_revision_counter(self):
        """A review re-entry (feedback set) resets the counter."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(
                human_feedback="looks good",
                plan=PlanSchema(
                    status="in_progress", plan_version=1, automated_plan_revisions=3
                ),
            ),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].automated_plan_revisions, 0)
        # The review round is recorded on the plan (durable history signal).
        self.assertEqual(update["plan"].human_feedback_rounds, 1)
        self.assertEqual(update["plan"].plan_version, 2)

    def test_automated_replan_increments_revision_counter(self):
        """A replan reason marks an automated replan and consumes the budget."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(
                replan_reason="tool failed",
                plan=PlanSchema(
                    status="in_progress", plan_version=1, automated_plan_revisions=1
                ),
            ),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].plan_version, 2)
        self.assertEqual(update["plan"].automated_plan_revisions, 2)

    def test_replan_reason_links_counter_without_in_progress_status(self):
        """A reason alone marks a replan, even if the plan status is stale."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                )
            ),
            KleaAgentState(
                plan=PlanSchema(plan_version=1, automated_plan_revisions=1),
                replan_reason="tool failed",
            ),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].automated_plan_revisions, 2)
        self.assertEqual(update["plan"].plan_version, 2)


class TestPlannerValidation(unittest.TestCase):
    """Kind/tool validation and the unplannable contract (ADR-0035 2026-09-19)."""

    def _planner(self, tools_info=None) -> Planner:
        if tools_info is None:
            tools_info = {"code": {"read_file": ToolInfo(read_only=True)}}
        return Planner(
            logger=logging.getLogger("test"),
            label="Planning",
            llm_models={"plan": object()},
            tools_info=tools_info,
        )

    @staticmethod
    def _steps(count: int) -> list[StepSchema]:
        return [
            StepSchema(
                step_number=i,
                summary=f"step {i}",
                suggested_tools=["read_file"],
            )
            for i in range(1, count + 1)
        ]

    def test_large_plan_is_not_capped(self):
        """Long-horizon plans are not rejected by an arbitrary step limit."""
        planner = self._planner()
        output = PlannerOutput(plan=PlannerPlanSchema(step_list=self._steps(100)))

        self.assertIsNone(
            planner._validate_result(output, KleaAgentState(), LLMNodeContext())
        )
        update = planner._update_state(
            output, KleaAgentState(query="q"), LLMNodeContext()
        )
        self.assertEqual(update["plan"].status, "in_progress")
        self.assertEqual(len(update["plan"].step_list), 100)

    def test_exhausted_validation_fails_closed(self):
        """An invalid plan that survives retries must not be accepted.

        The base retry loop exposes the last validation error through
        ``ctx.validation_feedback``; the Planner must fail closed instead of
        writing the invalid plan.
        """
        ctx = LLMNodeContext()
        ctx.validation_feedback = "step 1 depends on 2, which does not exist"
        invalid = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[
                    StepSchema(
                        step_number=1,
                        summary="do work",
                        suggested_tools=["read_file"],
                        depends_on=[2],
                    )
                ]
            )
        )

        update = self._planner()._update_state(invalid, KleaAgentState(query="q"), ctx)

        self.assertEqual(update["plan"].status, "unplannable")
        self.assertEqual(update["plan"].step_list, [])
        self.assertIn("plan validation failed", update["failure_reason"])
        self.assertIn(ctx.validation_feedback, update["failure_reason"])
        self.assertIn("Planning failed", update["messages_internal"][-1].content)

    def test_derived_replan_reason_suppressed_by_explicit_signals(self):
        """An explicit re-entry signal wins over the derived replan reason.

        The helper derives a one-liner only when nothing else explains the
        re-entry, so any explicit signal -- a replan reason, human feedback,
        answers to a needs_input question, validation feedback, or a plan that
        is no longer in progress -- must suppress it.  The helper's second
        wording branch (pending work blocked without a failed step) is covered
        too.
        """
        import logging

        # The helper only reads ``logger`` and a static prompt helper, so the
        # LLM wiring that ``__init__`` would configure is not needed here.
        planner = object.__new__(Planner)
        planner.logger = logging.getLogger(__name__)

        blocked = PlanSchema(
            step_list=[
                StepSchema(step_number=1, summary="fails", status="failed"),
                StepSchema(step_number=2, summary="blocked", depends_on=[1]),
            ],
            plan_version=2,
            status="in_progress",
        )
        # Baseline: the in-progress blocked plan does derive a reason.
        self.assertIn(
            "Step 1 failed and blocks pending step(s) 2",
            planner._derived_replan_reason(KleaAgentState(plan=blocked)),
        )

        # (a) an explicit replan reason is kept and suppresses the derived text.
        state = KleaAgentState(plan=blocked, replan_reason="real reason")
        self.assertEqual(
            planner._derived_replan_reason(state, validation_feedback=""), ""
        )
        self.assertEqual(state.replan_reason, "real reason")

        # (b) human feedback suppresses the derived text.
        state = KleaAgentState(plan=blocked, human_feedback="please change")
        self.assertEqual(
            planner._derived_replan_reason(state, validation_feedback=""), ""
        )

        # (c) answers to a needs_input question suppress the derived text.
        state = KleaAgentState(plan=blocked, human_input={1: ["answer"]})
        self.assertEqual(
            planner._derived_replan_reason(state, validation_feedback=""), ""
        )

        # (d) validation feedback suppresses the derived text.
        ctx = LLMNodeContext()
        ctx.validation_feedback = "plan validation failed: boom"
        self.assertEqual(
            planner._derived_replan_reason(
                KleaAgentState(plan=blocked),
                validation_feedback=ctx.validation_feedback,
            ),
            "",
        )

        # (e) a plan that is no longer in progress suppresses the derived text.
        settled = PlanSchema(plan_version=2, status="unplannable")
        self.assertEqual(
            planner._derived_replan_reason(
                KleaAgentState(plan=settled), validation_feedback=""
            ),
            "",
        )

        # Second wording branch: pending work with no failed step blocking it.
        cyclic = PlanSchema(
            step_list=[
                StepSchema(step_number=1, summary="waits on 2", depends_on=[2]),
                StepSchema(step_number=2, summary="waits on 1", depends_on=[1]),
            ],
            plan_version=2,
            status="in_progress",
        )
        self.assertIn(
            "Pending step(s) 1, 2 cannot start because their dependencies are "
            "unresolved",
            planner._derived_replan_reason(
                KleaAgentState(plan=cyclic), validation_feedback=""
            ),
        )

    def test_rejects_unplannable_with_steps(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                status="unplannable",
                step_list=[StepSchema(summary="s", suggested_tools=["read_file"])],
            )
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("unplannable", error)

    def test_rejects_empty_in_progress_plan(self):
        """There is no zero-step bypass: already-known facts need a step."""
        output = PlannerOutput(
            goal=GoalSchema(goal="g"),
            plan=PlannerPlanSchema(status="in_progress"),
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("at least one step", error)

    def test_accepts_chat_without_goal_or_steps(self):
        """Chat is a route signal: no goal and no steps are required."""
        output = PlannerOutput(plan=PlannerPlanSchema(status="chat"))
        self.assertIsNone(
            self._planner()._validate_result(output, KleaAgentState(), LLMNodeContext())
        )

    def test_rejects_chat_with_steps(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                status="chat",
                step_list=[StepSchema(summary="s", suggested_tools=["read_file"])],
            )
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("chat", error)

    def test_accepts_blocked_step_as_draft(self):
        """A blocked step is exempt from the executable-step tool check."""
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                status="needs_input",
                step_list=[StepSchema(summary="deploy", needs_input=["which env?"])],
            )
        )
        self.assertIsNone(
            self._planner()._validate_result(output, KleaAgentState(), LLMNodeContext())
        )

    def test_rejects_needs_input_without_questions(self):
        """needs_input with no blocked step is contradictory."""
        output = PlannerOutput(
            plan=PlannerPlanSchema(status="needs_input"), reason="which file?"
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("no step has questions", error)

    def test_blocked_step_forces_needs_input_status(self):
        """A step with questions makes the plan a draft, whatever status."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="deploy", needs_input=["env?"])]
                )
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "needs_input")
        self.assertEqual(update["plan"].step_list[0].needs_input, ["env?"])
        self.assertNotIn("failure_reason", update)

    def test_multiple_questions_on_a_step_are_carried(self):
        """A step may carry several questions for one interrupt."""
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[
                        StepSchema(
                            summary="deploy",
                            needs_input=["which file?", "which mode?"],
                        )
                    ]
                )
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "needs_input")
        self.assertEqual(
            update["plan"].step_list[0].needs_input, ["which file?", "which mode?"]
        )

    def test_rejects_tool_step_without_tools(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(step_list=[StepSchema(summary="s")])
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("names no tool", error)

    def test_rejects_tool_step_when_no_tools_available(self):
        """A tool step is invalid when there is nothing to bind or dispatch."""
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
            )
        )
        error = self._planner(tools_info={})._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("no tools are available", error)

    def test_rejects_tool_excluded_by_access_level(self):
        planner = self._planner(
            tools_info={
                "code": {
                    "read_file": ToolInfo(read_only=True),
                    "write_file": ToolInfo(read_only=False),
                }
            }
        )
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="write", suggested_tools=["write_file"])]
            )
        )
        error = planner._validate_result(
            output,
            KleaAgentState(access_level="read_only"),
            LLMNodeContext(),
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("does not permit", error)
        self.assertIn("read_only", error)

    def test_rejects_tool_of_a_disabled_server(self):
        """A step naming a disabled server's tool is rejected (issue 226)."""
        planner = self._planner(
            tools_info={
                "code": {
                    "bundled_read": ToolInfo(server="bundled"),
                    "nml_list": ToolInfo(server="nml"),
                }
            }
        )
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="list", suggested_tools=["nml_list"])]
            )
        )
        error = planner._validate_result(
            output,
            KleaAgentState(disabled_mcp_servers=["nml"]),
            LLMNodeContext(),
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("'nml' is disabled in this chat", error)

    def test_disabled_server_tools_are_not_disclosed(self):
        planner = self._planner(
            tools_info={
                "code": {
                    "bundled_read": ToolInfo(
                        short_description="read files", server="bundled"
                    ),
                    "nml_list": ToolInfo(short_description="list models", server="nml"),
                }
            }
        )
        state = KleaAgentState(disabled_mcp_servers=["nml"])

        description = planner._get_tool_descriptions(state)

        self.assertIn("read files", description)
        self.assertNotIn("list models", description)

    def test_rejects_unknown_tool(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="s", suggested_tools=["not_a_tool"])]
            )
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("unknown tool", error)

    def test_accepts_disclosed_read_only_tool(self):
        planner = self._planner(
            tools_info={
                "code": {
                    "read_file": ToolInfo(read_only=True),
                    "write_file": ToolInfo(read_only=False),
                }
            }
        )
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="read", suggested_tools=["read_file"])]
            )
        )
        self.assertIsNone(
            planner._validate_result(
                output,
                KleaAgentState(access_level="read_only"),
                LLMNodeContext(),
            )
        )

    def test_blocked_step_skips_tool_name_check(self):
        """A blocked draft need not name an available tool yet."""
        planner = self._planner(
            tools_info={"code": {"write_file": ToolInfo(read_only=False)}}
        )
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                status="needs_input",
                step_list=[
                    StepSchema(
                        summary="write",
                        needs_input=["which file?"],
                        suggested_tools=["write_file"],
                    )
                ],
            )
        )
        self.assertIsNone(
            planner._validate_result(
                output,
                KleaAgentState(access_level="read_only"),
                LLMNodeContext(),
            )
        )

    def test_rejects_reasoning_step_with_tools(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[
                    StepSchema(
                        summary="analyse",
                        kind="reasoning",
                        suggested_tools=["read_file"],
                    )
                ]
            )
        )
        error = self._planner()._validate_result(
            output, KleaAgentState(), LLMNodeContext()
        )
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIn("reasoning step but names tools", error)

    def test_accepts_reasoning_step_without_tools(self):
        output = PlannerOutput(
            plan=PlannerPlanSchema(
                step_list=[StepSchema(summary="analyse", kind="reasoning")]
            )
        )
        self.assertIsNone(
            self._planner()._validate_result(output, KleaAgentState(), LLMNodeContext())
        )

    def test_explicit_unplannable_uses_reason(self):
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(status="unplannable"),
                reason="required input file is missing",
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "unplannable")
        self.assertEqual(update["failure_reason"], "required input file is missing")

    def test_empty_plan_with_runnable_status_is_coerced(self):
        """No steps but a runnable status -> deterministic unplannable."""
        update = self._planner()._update_state(
            PlannerOutput(plan=PlannerPlanSchema(status="in_progress")),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertEqual(update["plan"].status, "unplannable")
        self.assertIn("failure_reason", update)

    def test_reason_recorded_with_plan(self):
        update = self._planner()._update_state(
            PlannerOutput(
                plan=PlannerPlanSchema(
                    step_list=[StepSchema(summary="s", suggested_tools=["read_file"])]
                ),
                reason="single read step",
            ),
            KleaAgentState(query="q"),
            LLMNodeContext(),
        )
        content = update["messages_internal"][0].content
        self.assertIn("Plan (in_progress)", content)
        self.assertIn("Reason: single read step", content)

    def test_unplannable_does_not_lock_goal(self):
        """A failed plan does not set the goal (handled before the goal lock)."""
        update = self._planner()._update_state(
            PlannerOutput(
                goal=GoalSchema(goal="g"),
                plan=PlannerPlanSchema(status="unplannable"),
                reason="impossible",
            ),
            KleaAgentState(),
            LLMNodeContext(),
        )
        self.assertNotIn("goal", update)


class TestPlannerToolDisclosure(unittest.TestCase):
    """The planner consumes the compact (short) tool description."""

    def _planner(self, tools_info=None) -> Planner:
        return Planner(
            logger=logging.getLogger("test"),
            label="Planning",
            llm_models={"plan": object()},
            tools_info=tools_info,
        )

    def test_tool_descriptions_prefer_short(self):
        planner = self._planner(
            {
                "code": {
                    "read": ToolInfo(
                        description="read -- full with Parameters:",
                        short_description="read -- docstring only",
                    )
                }
            }
        )
        self.assertEqual(
            planner._get_tool_descriptions(KleaAgentState()), "read -- docstring only"
        )

    def test_tool_descriptions_fall_back_to_full(self):
        planner = self._planner(
            {"code": {"read": ToolInfo(description="read -- full description")}}
        )
        self.assertEqual(
            planner._get_tool_descriptions(KleaAgentState()),
            "read -- full description",
        )

    def test_tool_descriptions_filtered_by_access_level(self):
        """read_only hides destructive and unannotated tools (ADR-0037)."""
        planner = self._planner(
            {
                "code": {
                    "read": ToolInfo(description="read tool", read_only=True),
                    "delete": ToolInfo(description="delete tool", destructive=True),
                    "plain": ToolInfo(description="plain tool"),
                }
            }
        )
        state = KleaAgentState(access_level="read_only")
        self.assertEqual(planner._get_tool_descriptions(state), "read tool")

    def test_tool_descriptions_full_includes_all(self):
        planner = self._planner(
            {
                "code": {
                    "read": ToolInfo(description="read tool", read_only=True),
                    "delete": ToolInfo(description="delete tool", destructive=True),
                }
            }
        )
        state = KleaAgentState(access_level="full")
        descriptions = planner._get_tool_descriptions(state)
        self.assertIn("read tool", descriptions)
        self.assertIn("delete tool", descriptions)

    def test_status_renders_the_plan_just_produced(self):
        """Status reads the new plan, not the pre-execution (empty) state.

        The incoming ``state`` on a turn's first Planner pass holds the empty
        plan ``InitGraphState`` reset.  The status section must render the plan
        from ``ctx.state_updates`` instead.
        """
        planner = self._planner()
        state = KleaAgentState()  # empty, default plan
        ctx = LLMNodeContext()
        ctx.state_updates = {
            "plan": PlanSchema(
                step_list=[
                    StepSchema(step_number=1, summary="a"),
                    StepSchema(step_number=2, summary="b"),
                ],
                status="in_progress",
            )
        }

        status = planner._get_status(state, ctx)

        assert status is not None
        self.assertIn("2 step(s)", status.summary)
        self.assertIn("[*] Step 1/2 a", status.display)
        self.assertNotEqual(status.display, "(no plan)")
        self.assertEqual(status.key, "plan")
        self.assertTrue(status.preformatted)
        self.assertTrue(status.display)
        _content = status.content
        assert _content is not None
        self.assertEqual(len(_content), 1)
        block = cast(ItemsBlock, _content[0])
        self.assertEqual(block.kind, "items")
        steps = ctx.state_updates["plan"].step_list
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

    def test_status_falls_back_to_state_plan(self):
        """Without state updates, status falls back to the incoming state plan."""
        planner = self._planner()
        state = KleaAgentState(plan=PlanSchema(step_list=[StepSchema(summary="only")]))

        status = planner._get_status(state, LLMNodeContext())

        assert status is not None
        self.assertIn("1 step(s)", status.summary)

    def test_status_heading_reports_progress(self):
        """The status heading counts resolved steps and rounds to a percentage."""
        plan = PlanSchema(
            step_list=[
                StepSchema(step_number=1, status="done"),
                StepSchema(step_number=2, status="done"),
                StepSchema(step_number=3, status="skipped"),
                StepSchema(step_number=4, status="pending"),
            ]
        )
        self.assertEqual(plan.status_heading(), "Plan (3/4, 75%)")

    def test_status_heading_puts_goal_on_its_own_line(self):
        """The goal is a second line, whitespace-collapsed but never cut early."""
        plan = PlanSchema(step_list=[StepSchema(step_number=1, status="done")])
        self.assertEqual(
            plan.status_heading(goal="Do the thing."),
            "Plan (1/1, 100%)\nGoal: Do the thing.",
        )
        self.assertEqual(
            plan.status_heading(goal="line one\n  line two"),
            "Plan (1/1, 100%)\nGoal: line one line two",
        )

    def test_status_heading_bounds_a_long_goal(self):
        """A long goal wraps over as many lines as it needs, with no cut marker."""
        from klea_utils.ui.status_layout import (
            MAX_PLAN_GOAL_LINES,
            PLAN_GOAL_ELLIPSIS,
            PLAN_GOAL_WRAP_CHARS,
        )

        plan = PlanSchema(step_list=[StepSchema(step_number=1, status="done")])
        goal = " ".join(["validate the plan status heading"] * 40)
        lines = plan.status_heading(goal=goal).split("\n")

        # The progress line comes first and alone; the goal block follows it.
        self.assertEqual(lines[0], "Plan (1/1, 100%)")
        self.assertTrue(lines[1].startswith("Goal:"), lines)

        # The goal block is not clipped: every line is within the wrap width.
        goal_lines = lines[1:]
        self.assertGreater(len(goal_lines), MAX_PLAN_GOAL_LINES, lines)
        self.assertEqual(" ".join(goal_lines), "Goal: " + goal, lines)
        self.assertNotIn(PLAN_GOAL_ELLIPSIS, "\n".join(lines), lines)

        # The bound is on the whole goal line, ``Goal: `` prefix included.
        for line in goal_lines:
            self.assertLessEqual(len(line), PLAN_GOAL_WRAP_CHARS, lines)

    def test_status_heading_bare_label_when_empty(self):
        """A plan with no steps yields the bare label."""
        self.assertEqual(PlanSchema().status_heading(), "Plan")
        self.assertEqual(PlanSchema().status_heading("Progress"), "Progress")


def _prompt_planner() -> Planner:
    """Build a Planner for prompt-variable rendering tests."""
    return Planner(
        logger=logging.getLogger("test"),
        label="Planning",
        llm_models={"plan": object()},
        tools_info={"code": {"read_file": ToolInfo(read_only=True)}},
    )


def _isolate_skill_roots(tmp_path, monkeypatch) -> None:
    """Point every skill-discovery root at a *tmp_path* subdirectory."""
    monkeypatch.setenv("AGENT_SKILLS_PATH", str(tmp_path / "no-user"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))


def test_planner_skills_block_empty_without_skills(tmp_path, monkeypatch):
    """No discoverable skill omits the catalog block entirely."""
    _isolate_skill_roots(tmp_path, monkeypatch)
    state = KleaAgentState(query="q")
    state.project_root = str(tmp_path)

    variables = _prompt_planner()._get_prompt_variables(state, LLMNodeContext())

    assert variables["skills_block"] == ""


def test_planner_skills_block_lists_discovered_skills(tmp_path, monkeypatch):
    """A discovered skill contributes its name and description."""
    _isolate_skill_roots(tmp_path, monkeypatch)
    skill_dir = tmp_path / ".agents" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo-skill\n"
        "description: A demonstration skill.\n"
        "---\n"
        "\n"
        "Body text.\n",
        encoding="utf-8",
    )
    state = KleaAgentState(query="q")
    state.project_root = str(tmp_path)

    variables = _prompt_planner()._get_prompt_variables(state, LLMNodeContext())

    block = variables["skills_block"]
    assert block
    assert "demo-skill" in block
    assert "A demonstration skill." in block


if __name__ == "__main__":
    unittest.main()
