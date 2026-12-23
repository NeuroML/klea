#!/usr/bin/env python3
"""
Tests for the agent AnswerFromResults node (ADR-0035).

File: tests/test_answer_from_results.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
import unittest

from klea_agent.nodes.answer_from_results import AnswerFromResults, AnswerSchema
from klea_agent.schemas import (
    ArtefactSchema,
    ClaimVerification,
    GoalSchema,
    KleaAgentState,
    PlanSchema,
    StepEvidence,
    StepEvidenceRecord,
    StepSchema,
    StoreClaimSource,
)
from klea_utils.llm import LLMModel
from klea_utils.nodes.context import LLMNodeContext
from langchain_core.messages import AIMessage
from langchain_core.prompts import ChatPromptTemplate


class TestAnswerFromResults(unittest.TestCase):
    """Synthesis writes ``message_for_user``; never judges."""

    def _node(self) -> AnswerFromResults:
        return AnswerFromResults(
            logger=logging.getLogger("test"),
            label="Composing answer",
            llm_models={"chat": object()},
        )

    def _state(self) -> KleaAgentState:
        state = KleaAgentState(query="list files")
        state.goal = GoalSchema(goal="list files", success_criteria="listed")
        state.plan = PlanSchema(
            step_list=[
                StepSchema(
                    step_number=1,
                    summary="list files",
                    success_criteria="files listed",
                    status="done",
                )
            ],
            status="completed",
        )
        return state

    def test_writes_message_from_answer(self):
        update = self._node()._update_state(
            AnswerSchema(answer="here you go"), self._state(), LLMNodeContext()
        )
        self.assertEqual(update["message_for_user"], "here you go")

    def test_empty_answer_falls_back_to_step_summary(self):
        update = self._node()._update_state(
            AnswerSchema(), self._state(), LLMNodeContext()
        )
        self.assertIn("list files", update["message_for_user"])

    def test_writes_bounded_continuation_evidence(self):
        update = self._node()._update_state(
            AnswerSchema(answer="here you go"), self._state(), LLMNodeContext()
        )

        evidence = update["continuation_evidence"]
        self.assertEqual(evidence.goal, "list files")
        self.assertEqual(evidence.final_answer, "here you go")
        self.assertEqual(evidence.steps[0].step_number, 1)
        self.assertEqual(evidence.steps[0].status, "done")

    def test_prompt_variables_include_plan_and_goal(self):
        variables = self._node()._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertIn("list files", variables["goal"])
        self.assertIn("list files", variables["plan"])
        self.assertIn("observations", variables)
        self.assertEqual(variables["outcome"], "success")
        # On success the outcome-detail block is omitted entirely.
        self.assertEqual(variables["outcome_details"], "")

    def test_prompt_includes_rendered_discovery(self):
        state = self._state()
        state.discovery_persistent.upsert("AGENTS.md", "use uv")
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("### AGENTS.md", variables["discovery"])
        self.assertIn("use uv", variables["discovery"])

    def test_prompt_variables_include_artefacts(self):
        state = self._state()
        state.artefacts["earlier"] = ArtefactSchema(
            id_="earlier", type_="result", content="earlier finding X"
        )
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("earlier finding X", variables["artefacts"])

    def test_prompt_artefacts_sentinel_when_empty(self):
        variables = self._node()._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertEqual(variables["artefacts"], "(no artefacts)")

    def test_user_prompt_renders_artefacts_section(self):
        state = self._state()
        state.artefacts["earlier"] = ArtefactSchema(
            id_="earlier", type_="result", content="earlier finding X"
        )
        node = self._node()
        variables = node._get_prompt_variables(state, LLMNodeContext())
        template = ChatPromptTemplate(
            [("human", node._load_prompt_file("AnswerFromResults_user"))]
        )
        text = template.format_messages(**variables)[0].content
        self.assertIn("Earlier results (artefacts)", text)
        self.assertIn("earlier finding X", text)

    def test_prompt_omits_plan_history_for_single_plan(self):
        variables = self._node()._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertEqual(variables["plan_history_block"], "")

    def test_prompt_includes_plan_history_after_review(self):
        state = self._state()
        state.plan.plan_version = 2
        state.plan.human_feedback_rounds = 1
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("## Plan history", variables["plan_history_block"])
        self.assertIn("version 2", variables["plan_history_block"])
        self.assertIn("1 human review round(s)", variables["plan_history_block"])

    def _failed_state(self) -> KleaAgentState:
        state = KleaAgentState(query="do x")
        state.plan = PlanSchema(status="aborted")
        state.failure_reason = "tool-round budget exhausted"
        return state

    def test_failure_outcome_in_prompt_variables(self):
        variables = self._node()._get_prompt_variables(
            self._failed_state(), LLMNodeContext()
        )
        self.assertEqual(variables["outcome"], "failure")
        self.assertEqual(
            variables["outcome_details"], "Failure reason: tool-round budget exhausted"
        )

    def test_failure_fallback_mentions_reason(self):
        answer = self._node()._fallback_answer(self._failed_state())
        self.assertIn("could not complete", answer)
        self.assertIn("tool-round budget exhausted", answer)

    def test_unplannable_plan_is_failure(self):
        state = KleaAgentState(query="do x")
        state.plan = PlanSchema(status="unplannable")
        self.assertTrue(self._node()._is_failure(state))

    def test_success_persists_deliverable_artefact(self):
        update = self._node()._update_state(
            AnswerSchema(answer="here you go"), self._state(), LLMNodeContext()
        )
        artefacts = update["artefacts"]
        assert len(artefacts) == 1
        artefact = next(iter(artefacts.values()))
        assert artefact.type_ == "result"
        assert "list files" in artefact.content
        assert artefact.metadata["goal"] == "list files"

    def test_same_goal_supersedes_artefact(self):
        node = self._node()
        first = node._update_state(
            AnswerSchema(answer="a"), self._state(), LLMNodeContext()
        )
        state = self._state()
        state.artefacts = first["artefacts"]
        second = node._update_state(AnswerSchema(answer="b"), state, LLMNodeContext())
        assert len(second["artefacts"]) == 1
        assert "b" in next(iter(second["artefacts"].values())).content

    def test_superseded_artefact_moves_to_most_recent(self):
        """A re-run counts as a fresh write for the bounded prompt block."""
        node = self._node()
        first = node._update_state(
            AnswerSchema(answer="first"), self._state(), LLMNodeContext()
        )
        state = self._state()
        state.artefacts = {
            **first["artefacts"],
            "other": ArtefactSchema(id_="other", content="other result"),
        }
        second = node._update_state(
            AnswerSchema(answer="second"), state, LLMNodeContext()
        )
        # The re-authored goal artefact is now the last (newest) entry.
        assert list(second["artefacts"]) == ["other", "list-files"]

    def test_failure_does_not_persist_artefact(self):
        update = self._node()._update_state(
            AnswerSchema(answer="failed"), self._failed_state(), LLMNodeContext()
        )
        assert "artefacts" not in update

    def test_only_deliverable_is_persisted_not_observations(self):
        """Artefacts hold the concise result, not the step observations.

        The full reply also reaches ``messages`` via ``AnswerUser`` (lossy
        continuity); only the deliverable is session-scoped, so intermediate
        tool/reasoning outputs (``step_outputs``) must not leak into
        ``artefacts``.
        """
        state = self._state()
        state.step_outputs = {1: []}
        update = self._node()._update_state(
            AnswerSchema(answer="the concise result"), state, LLMNodeContext()
        )
        artefact = next(iter(update["artefacts"].values()))
        assert "the concise result" in artefact.content
        assert "step_outputs" not in artefact.content
        # The reply itself is delivered via message_for_user (-> messages).
        assert update["message_for_user"] == "the concise result"

    def test_system_prompt_reports_model_identity(self):
        """The answer-composer can answer which model is replying."""
        node = AnswerFromResults(
            logger=logging.getLogger("test"),
            label="Composing answer",
            llm_models={"chat": LLMModel(instance=None, model_name="openai:gpt-4o")},
        )
        prompt = node._get_system_prompt(self._state(), LLMNodeContext())
        assert isinstance(prompt, str)
        assert "Model in use: openai:gpt-4o" in prompt

    def test_prose_reply_is_recovered_as_the_answer(self):
        """A prose reply that fails JSON parsing is used as the answer."""
        result = self._node()._process_output(
            LLMNodeContext(
                output=AIMessage(content="The tests now pass on macOS."),
                output_schema=AnswerSchema,
            )
        )
        assert result == AnswerSchema(answer="The tests now pass on macOS.")

    def test_prose_recovery_strips_thought_prefix(self):
        """Only the text after ``</think>`` becomes the recovered answer."""
        result = self._node()._process_output(
            LLMNodeContext(
                output=AIMessage(content="internal thought</think>The result."),
                output_schema=AnswerSchema,
            )
        )
        assert result == AnswerSchema(answer="The result.")

    def test_broken_json_is_not_recovered_as_an_answer(self):
        """Broken JSON-looking output falls back to an empty result."""
        result = self._node()._get_default_error_result(
            LLMNodeContext(output=AIMessage(content='{"answer": '))
        )
        assert result == AnswerSchema()

    def test_empty_answer_falls_back_to_plan_with_status(self):
        """Empty synthesis shows the plan and its outcome, not tool results."""
        state = self._state()
        update = self._node()._update_state(AnswerSchema(), state, LLMNodeContext())
        answer = update["message_for_user"]
        assert "The task plan completed successfully." in answer
        assert "list files" in answer
        assert "## Tool Results" not in answer

    def test_failure_fallback_shows_plan_and_reason(self):
        """A failed synthesis reports the reason and renders the plan."""
        state = self._failed_state()
        answer = self._node()._fallback_answer(state)
        assert "tool-round budget exhausted" in answer
        assert "aborted" in answer.lower()

    def _scientific_state(self) -> KleaAgentState:
        state = self._state()
        state.mode.resolved = "scientific"
        return state

    def test_general_mode_omits_scientific_blocks(self):
        node = self._node()
        variables = node._get_prompt_variables(self._state(), LLMNodeContext())
        self.assertEqual(variables["scientific_mode_block"], "")
        self.assertEqual(variables["corpus_coverage_block"], "")
        self.assertEqual(variables["step_evidence_block"], "")
        self.assertEqual(variables["claim_verification_block"], "")
        template = ChatPromptTemplate(
            [("human", node._load_prompt_file("AnswerFromResults_user"))]
        )
        text = template.format_messages(**variables)[0].content
        for heading in (
            "Scientific mode",
            "Corpus coverage",
            "Retrieved evidence",
            "Claim verification",
        ):
            self.assertNotIn(heading, text)

    def test_scientific_mode_block_only_needs_scientific_mode(self):
        variables = self._node()._get_prompt_variables(
            self._scientific_state(), LLMNodeContext()
        )
        self.assertIn("Scientific mode", variables["scientific_mode_block"])
        self.assertIn("verified", variables["scientific_mode_block"])
        self.assertIn("unverified", variables["scientific_mode_block"])
        self.assertEqual(variables["corpus_coverage_block"], "")
        self.assertEqual(variables["step_evidence_block"], "")
        self.assertEqual(variables["claim_verification_block"], "")

    def test_scientific_mode_empty_fields_omit_each_block(self):
        state = self._scientific_state()
        state.corpus_coverage = "   "
        state.step_evidence = {}
        state.claim_verification = {}
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        self.assertIn("Scientific mode", variables["scientific_mode_block"])
        self.assertEqual(variables["corpus_coverage_block"], "")
        self.assertEqual(variables["step_evidence_block"], "")
        self.assertEqual(variables["claim_verification_block"], "")

    def test_scientific_mode_renders_corpus_coverage(self):
        state = self._scientific_state()
        state.corpus_coverage = "3 domains, 42 files (abstract-only)"
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        block = variables["corpus_coverage_block"]
        self.assertIn("Corpus coverage", block)
        self.assertIn("3 domains, 42 files (abstract-only)", block)
        self.assertEqual(variables["step_evidence_block"], "")
        self.assertEqual(variables["claim_verification_block"], "")

    def test_scientific_mode_renders_step_evidence(self):
        from klea_agent.schemas import StepEvidenceHit

        state = self._scientific_state()
        state.step_evidence = {
            1: StepEvidenceRecord(
                required=True,
                reason="verify mechanism",
                domain="pmc",
                attempts=1,
                evidence=[
                    StepEvidence(
                        query="voltage clamp",
                        file_name="pmc123.txt",
                        headings=["Intro", "Methods"],
                        hits=[
                            StepEvidenceHit(
                                file_name="pmc123.txt",
                                headings=["Methods"],
                                text="the measured passage",
                            )
                        ],
                        failed=False,
                    )
                ],
            ),
            2: StepEvidenceRecord(
                required=False,
                reason="",
                domain="",
                attempts=0,
                evidence=[],
            ),
        }
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        block = variables["step_evidence_block"]
        self.assertIn("Retrieved evidence", block)
        self.assertIn("### Step 1", block)
        self.assertIn("required: True; domain: pmc; attempts: 1", block)
        self.assertIn("reason: verify mechanism", block)
        self.assertIn(
            "- attempt 1: query: voltage clamp; file: pmc123.txt; "
            "headings: Intro > Methods; failed: False",
            block,
        )
        self.assertIn("  - Hit 1: file: pmc123.txt; headings: Methods", block)
        self.assertIn("    text: the measured passage", block)
        self.assertIn("### Step 2", block)
        self.assertIn("required: False; domain: (none); attempts: 0", block)
        self.assertIn("- no lookup attempts recorded", block)

    def test_scientific_mode_renders_claim_verification(self):
        state = self._scientific_state()
        state.claim_verification = {
            2: [
                ClaimVerification(
                    claim="channel opens at -40 mV",
                    verdict="verified",
                    reason="matches source",
                    origin="store",
                    cited_step=1,
                    user_attribution="none",
                    quote="opened at -40 mV",
                    source=StoreClaimSource(
                        domain="pmc",
                        file_name="pmc123.txt",
                        headings=["Results", "Figure 1"],
                    ),
                ),
                ClaimVerification(
                    claim="current is 10 pA",
                    verdict="",
                    reason="no source",
                    origin="user_supplied",
                    cited_step=0,
                    user_attribution="user",
                    quote="",
                    source=None,
                ),
            ],
        }
        variables = self._node()._get_prompt_variables(state, LLMNodeContext())
        block = variables["claim_verification_block"]
        self.assertIn("Claim verification", block)
        self.assertIn("### Step 2", block)
        self.assertIn("claim 1: channel opens at -40 mV", block)
        self.assertIn("verdict: verified; origin: store; cited_step: 1", block)
        self.assertIn("user_attribution: none", block)
        self.assertIn(
            "source: domain: pmc; file: pmc123.txt; headings: Results > Figure 1",
            block,
        )
        self.assertIn("reason: matches source; quote: opened at -40 mV", block)
        self.assertIn("claim 2: current is 10 pA", block)
        self.assertIn(
            "verdict: unverified; origin: user_supplied; cited_step: 0", block
        )
        self.assertIn("user_attribution: user", block)
        self.assertIn("source: (none)", block)
        self.assertIn("reason: no source; quote: (none)", block)

    def test_scientific_mode_blocks_render_in_user_prompt(self):
        state = self._scientific_state()
        state.corpus_coverage = "3 domains, 42 files (abstract-only)"
        state.step_evidence = {
            1: StepEvidenceRecord(
                required=True,
                reason="verify mechanism",
                domain="pmc",
                attempts=1,
                evidence=[
                    StepEvidence(
                        query="voltage clamp",
                        file_name="pmc123.txt",
                        headings=["Intro", "Methods"],
                        failed=False,
                    )
                ],
            )
        }
        state.claim_verification = {
            2: [
                ClaimVerification(
                    claim="channel opens at -40 mV",
                    verdict="verified",
                    reason="matches source",
                    origin="store",
                    cited_step=1,
                    user_attribution="none",
                    quote="opened at -40 mV",
                    source=StoreClaimSource(
                        domain="pmc",
                        file_name="pmc123.txt",
                        headings=["Results", "Figure 1"],
                    ),
                )
            ]
        }
        node = self._node()
        variables = node._get_prompt_variables(state, LLMNodeContext())
        template = ChatPromptTemplate(
            [("human", node._load_prompt_file("AnswerFromResults_user"))]
        )
        text = template.format_messages(**variables)[0].content
        for heading in (
            "Scientific mode",
            "Corpus coverage",
            "Retrieved evidence",
            "Claim verification",
        ):
            self.assertIn(heading, text)


if __name__ == "__main__":
    unittest.main()
