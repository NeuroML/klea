#!/usr/bin/env python3
"""
Await-human node (agent policy)

See ``devdocs/adr/0046-hitl-interrupt-resume.md`` and
``devdocs/system/api-sse-sequence.md``.

File: klea_agent/nodes/await_human.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import logging
from typing import Any, Literal, override

from klea_utils.nodes.await_human import AwaitHumanNode
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import BaseModel

from klea_agent.schemas import KleaAgentState

logger = logging.getLogger(__name__)


class ReviewResponse(BaseModel):
    """Resume payload for a plan review (the review ``hitl_response_schema``).

    ``action="cancel"`` cancels the run.  ``action="answer"`` carries the
    decision: ``approve`` runs the plan, ``revise`` sends ``feedback`` back to
    the Planner.
    """

    action: Literal["answer", "cancel"] = "answer"
    decision: Literal["approve", "revise"] = "approve"
    feedback: str = ""


#: Opening of the help question ``Planner._guidance_step`` synthesizes when the
#: automated replan budget is exhausted (the one input ask that shows the plan
#: history).  ``tests/test_await_human.py`` pins it by building the guidance
#: step through ``Planner._guidance_step``, so the two literals cannot drift.
GUIDANCE_QUESTION_PREFIX = "The automated replan budget is exhausted."


class AwaitHuman(AwaitHumanNode[KleaAgentState]):
    """Agent policy for the generic HITL node (ADR-0046).

    One class, two instances:

    * ``kind="review"`` presents a review step for an explicit approve/revise
      decision (or cancel): a plan approval before any work, or a progress
      checkpoint after some steps have run (ADR-0051).  An approval marks the
      review step(s) at the frontier ``done`` and the router dispatches
      straight into the execution loop -- no Planner call; a revision carries
      ``feedback`` back to the Planner.
    * ``kind="input"`` asks the questions on the plan's blocked steps (all
      batched into one interrupt) and writes the answers to ``human_input`` so
      the Planner can re-author a runnable plan.

    A cancel marks the plan ``user_cancelled``, records a note in
    ``messages``, and lets the router send the run to a terminal reply; the
    remaining plan never executes.  The interrupt mechanism itself is the
    shared :class:`~klea_utils.nodes.await_human.AwaitHumanNode` template.

    Reference: https://docs.langchain.com/oss/python/langgraph/interrupts
    """

    def __init__(
        self,
        logger: logging.Logger,
        label: str,
        *,
        kind: Literal["review", "input"],
    ):
        """Initialise with a logger.

        :param logger: Logger instance
        :param label: Human-readable label for UI progress display
        :param kind: Which ask this instance presents (``review`` | ``input``)
        """
        super().__init__(logger, label, kind=kind)

    @override
    def _ask(self, state: KleaAgentState) -> dict[str, Any]:
        """Return the interrupt payload shown to the user."""
        self.logger.debug(
            "AwaitHuman._ask: entry kind=%s plan_status=%s needs_input_steps=%s",
            self.kind,
            state.plan.status,
            [step.step_number for step in state.plan.step_list if step.needs_input],
        )
        if self.kind == "input":
            # Flatten the blocked steps' questions; a step with questions is a
            # draft step that cannot run until they are answered (ADR-0046).
            questions = [
                {
                    "step_number": step.step_number,
                    "summary": step.summary,
                    "question": question,
                }
                for step in state.plan.step_list
                for question in step.needs_input
            ]
            payload: dict[str, Any] = {"kind": "input", "questions": questions}
            if getattr(state, "plan_history", None) and any(
                question.startswith(GUIDANCE_QUESTION_PREFIX)
                for step in state.plan.step_list
                for question in step.needs_input
            ):
                # A guidance ask follows automated replans: show the attempts
                # that already failed so the user can give informed direction.
                payload["sections"] = state.plan_history_sections()
            self.logger.debug(
                "AwaitHuman._ask: pausing for input with %d question(s)",
                len(questions),
            )
            return payload
        # A review is either a whole-plan approval (before any work) or a
        # progress checkpoint (after work); ``review_sections`` adapts the
        # headline and content to the review's position (ADR-0051).  Every
        # pending step is listed, including the review gates (marked as human
        # checkpoints), so the plan is shown complete; completed steps live in
        # the transcript and inspection pane.
        headline, sections = state.review_sections()
        self.logger.debug(
            "AwaitHuman._ask: pausing for review decision (%d section(s))",
            len(sections),
        )
        return {
            "kind": "review",
            "headline": headline,
            "question": "Approve, request changes, or cancel.",
            "sections": sections,
        }

    @override
    def _hitl_response_schema(
        self, state: KleaAgentState, payload: dict[str, Any]
    ) -> type[BaseModel] | None:
        """Return the typed review response model (inputs stay free text)."""
        if self.kind == "review":
            return ReviewResponse
        return None

    @override
    def _on_answer(
        self, state: KleaAgentState, answers: dict[str, Any]
    ) -> dict[str, Any]:
        """Apply the review decision, or record the supplied facts."""
        self.logger.debug(
            "AwaitHuman._on_answer: resume kind=%s answer_keys=%s",
            self.kind,
            sorted(answers.keys()),
        )
        if self.kind == "review":
            return self._apply_review(state, answers)
        answers_list = [str(answer) for answer in (answers.get("answers") or [])]
        human_input = self._map_answers(state, answers_list)
        self.logger.debug(
            "AwaitHuman._on_answer: human_input_steps=%s",
            sorted(human_input.keys()),
        )
        return {
            "human_input": human_input,
            "replan_reason": "",
            "failure_reason": "",
            "messages": [
                *state.messages,
                HumanMessage(content=self._render_answers(state, human_input)),
            ],
        }

    @staticmethod
    def _map_answers(state: KleaAgentState, answers: list[str]) -> dict[int, list[str]]:
        """Map the positional answers back onto the blocked steps."""
        mapping: dict[int, list[str]] = {}
        index = 0
        for step in state.plan.step_list:
            if not step.needs_input:
                continue
            count = len(step.needs_input)
            mapping[step.step_number] = answers[index : index + count]
            index += count
        return mapping

    @staticmethod
    def _render_answers(
        state: KleaAgentState, human_input: dict[int, list[str]]
    ) -> str:
        """Render the answers against their step's question for the transcript.

        Each answer follows its question on the next line, with one blank line
        between pairs (matching the API transcript); a blank answer renders as
        ``(no answer)``, so no pairs at all renders as ``""``.
        """
        asked = {step.step_number: step.needs_input for step in state.plan.step_list}
        pairs: list[str] = []
        for step_number, answers in human_input.items():
            questions = asked.get(step_number, [])
            for index, answer in enumerate(answers):
                question = questions[index] if index < len(questions) else ""
                if not question.strip():
                    question = "(question)"
                if not answer.strip():
                    answer = "(no answer)"
                pairs.append(f"{question}\n{answer}")
        return "\n\n".join(pairs)

    def _apply_review(
        self, state: KleaAgentState, answers: dict[str, Any]
    ) -> dict[str, Any]:
        """Approve (run the plan) or revise (back to the Planner)."""
        decision = str(answers.get("decision", "approve"))
        feedback = str(answers.get("feedback", ""))
        if decision == "approve":
            # A human approval resolves the review step(s) at the frontier
            # (ADR-0051): mark them done so the router dispatches straight into
            # the execution loop (no Planner call), and account for the review
            # round.  Revisions leave the review step pending (the router sends
            # the feedback back to the Planner).
            plan = state.plan.model_copy(deep=True)
            for step in plan.review_frontier():
                step.status = "done"
            plan.status = "in_progress"
            plan.human_feedback_rounds = state.plan.human_feedback_rounds + 1
            plan.automated_plan_revisions = 0
            return {
                "plan": plan,
                "human_feedback": "",
                "replan_reason": "",
                # The digest was for the gate just resolved; clear it so a
                # following gate with no new work cannot show a stale digest.
                "review_progress": "",
                "messages": [
                    *state.messages,
                    AIMessage(content="Continue"),
                ],
            }
        note = (
            f"Revise with feedback:\n{feedback}"
            if feedback.strip()
            else "Revise with feedback:"
        )
        return {
            # Always non-empty: the router treats a set ``human_feedback`` as
            # the revision signal (an approval clears it).
            "human_feedback": feedback or "Please revise the plan.",
            "replan_reason": "",
            # The plan is re-authored, so the old gate's digest is stale.
            "review_progress": "",
            "messages": [*state.messages, HumanMessage(content=note)],
        }

    @override
    def _on_cancel(
        self, state: KleaAgentState, payload: dict[str, Any]
    ) -> dict[str, Any]:
        """Mark the plan cancelled and record a note.

        The note is written into ``messages`` because ``AnswerFromResults``
        does not append the reply to them, so the next turn's Planner would
        otherwise not see the cancellation.  A note-only message (no plan
        content) is deliberate: a cancelled plan is not carried forward.
        """
        question = str(payload.get("question", "")) or "; ".join(
            str(entry.get("question", ""))
            for entry in (payload.get("questions") or [])
            if isinstance(entry, dict)
        )
        note = (
            "User cancelled the run while awaiting an answer to: "
            f"{question or '(the pending question)'}  "
            "No remaining steps were executed."
        )
        return {
            "replan_reason": "",
            "plan": state.plan.model_copy(update={"status": "user_cancelled"}),
            "messages": [*state.messages, AIMessage(content=note)],
        }

    @override
    def _hitl_enabled(self, state: KleaAgentState) -> bool:
        """Return whether HITL is enabled for this run."""
        return getattr(state, "hitl_enabled", True)

    @override
    def _on_hitl_off(
        self, state: KleaAgentState, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Auto-reply instead of interrupting when HITL is off.

        :param state: The current agent state.
        :param payload: The interrupt payload the ask would have shown.
        :returns: The state update to apply, or ``None`` when HITL is on.
        """
        if self._hitl_enabled(state):
            return None
        if self.kind == "review":
            plan = state.plan.model_copy(deep=True)
            for step in plan.review_frontier():
                step.status = "done"
            plan.status = "in_progress"
            plan.human_feedback_rounds = state.plan.human_feedback_rounds + 1
            plan.automated_plan_revisions = 0
            return {
                "plan": plan,
                "human_feedback": "",
                "review_progress": "",
                "replan_reason": "",
                "messages": [
                    *state.messages,
                    AIMessage(
                        content="Auto-approved (no human available; HITL disabled)."
                    ),
                ],
            }
        answer = (
            "No human is available to answer questions (HITL is disabled). Do "
            "not ask further questions: proceed with your best judgement using "
            "the available tools, state your assumptions explicitly, and if the "
            "step is genuinely impossible mark it failed with the reason and "
            "finish with the best partial answer."
        )
        count = sum(
            len(step.needs_input) for step in state.plan.step_list if step.needs_input
        )
        human_input = self._map_answers(state, [answer] * count)
        return {
            "human_input": human_input,
            "replan_reason": "",
            "failure_reason": "",
            "messages": [
                *state.messages,
                HumanMessage(content=self._render_answers(state, human_input)),
            ],
        }
