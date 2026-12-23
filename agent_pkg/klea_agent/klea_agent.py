#!/usr/bin/env python3
"""
Klea agent framework implementation

See ``devdocs/system/c4-component-agent.md`` and
``devdocs/system/agent-general-path-control-flow.md``; ADRs 0029, 0030,
0032 and 0035.

File: klea_agent.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from typing import Any, final, override

from fastmcp.client.client import CallToolResult
from fastmcp.mcp_config import MCPConfig
from klea_utils.commands.graph import command_query_router, command_route_router
from klea_utils.graph.base import BaseLangGraph
from klea_utils.graph.context import KleaRunContext
from klea_utils.llm import create_configurable_model
from klea_utils.nodes.command import CommandNode
from klea_utils.nodes.fixed_answer import FixedAnswer
from klea_utils.nodes.guard import GuardNode
from klea_utils.nodes.guard_router import GuardRouterNode
from klea_utils.nodes.summarise_memory import SummariseMemoryNode
from klea_utils.nodes.tools_picker import MAX_BATCH_STEPS
from klea_utils.paths import STORAGE_ROOT_ENV
from klea_utils.skills.errors import SkillValidationError
from klea_utils.skills.models import DEFAULT_BODY_CHAR_LIMIT, DEFAULT_MAX_LOADED
from klea_utils.stores.config import RetrieverConfig
from klea_utils.tools import tool_call_errors
from langgraph.graph import END, START, StateGraph
from mcp.types import TextContent

from klea_agent.commands import build_agent_commands
from klea_agent.nodes.agent_tools_caller import AgentToolsCaller, plan_step_summaries
from klea_agent.nodes.answer_from_results import AnswerFromResults
from klea_agent.nodes.answer_user import AnswerUser
from klea_agent.nodes.await_human import AwaitHuman
from klea_agent.nodes.init_graph import InitGraphState
from klea_agent.nodes.mode_router import ModeDecision, ModeInformer
from klea_agent.nodes.operational_evaluator import OperationalEvaluator
from klea_agent.nodes.planner import Planner
from klea_agent.nodes.reasoning import ReasoningNode
from klea_agent.nodes.reset_state import ResetState
from klea_agent.nodes.review_progress import ReviewProgress
from klea_agent.nodes.route_decision import RouteDecision
from klea_agent.nodes.tool_call_binder import ToolCallBinder
from klea_agent.nodes.triage_router import (
    TriageRouter,
    current_step_key,
    update_tool_retry_counts,
)
from klea_agent.skill_tool import (
    SKILL_TOOL_NAME,
    add_skill_item,
    register_agent_tools,
)

from .config import AppConfig
from .schemas import (
    AbandonedPlanEvidence,
    ArtefactSchema,
    ClaimVerification,
    CodeSchema,
    ContinuationEvidence,
    ContinuationStepEvidence,
    Discovery,
    DiscoveryItem,
    EvaluationSchema,
    GoalSchema,
    KleaAgentState,
    Mode,
    PlannerOutput,
    PlannerPlanSchema,
    PlanRevision,
    PlanSchema,
    ReasoningSchema,
    RouteSchema,
    StepEvaluation,
    StepEvidence,
    StepEvidenceHit,
    StepEvidenceRecord,
    StepOutput,
    StepSchema,
    StoreClaimSource,
    format_call_signature,
)


@final
class KleaAgent(BaseLangGraph):
    """Klea Agent implementation"""

    env_prefix = "KLEA_AGENT_"
    env_var = "KLEA_AGENT_ENV_FILE"
    env_file_default = "klea_agent.env"
    config_class = AppConfig
    #: No default config file: without ``--profile`` (or an explicit
    #: ``KLEA_AGENT_APP_CONFIG_FILE``) the agent runs from ``AppConfig``
    #: defaults plus env vars, and models can be set in the web UI.  Unlike
    #: RAG, no JSON config is required.
    config_file_default = ""
    graph_name = "klea-agent"
    #: ``KLEA_AGENT_HOME`` relocates the agent backend's storage root.
    storage_root_env = STORAGE_ROOT_ENV

    #: Cap on accumulated tool results kept per step (bounds checkpoint and
    #: prompt size); only the most recent results are retained.
    MAX_STEP_RESULTS = 20

    # type hints
    app_config: AppConfig

    def __init__(
        self,
        logging_level: int = logging.INFO,
        checkpoint: str = "inmemory",
    ):
        """Initialise"""
        super().__init__(logging_level=logging_level, checkpoint=checkpoint)
        #: Consecutive empty picker selections retried before the empty round
        #: proceeds to the Evaluator (ADR-0035).
        self._max_picker_retries = 2

    @override
    def _setup_models(self) -> None:
        """Set up the LLM chat model

        A single ``_ConfigurableModel`` is shared across all roles.  Each
        role's ``model_name`` is populated by the base class from the
        ``{role}_model`` env field after the env is loaded.  The guard role
        is optional and not modifiable per request.
        """
        from klea_utils.llm import LLMModel

        model = create_configurable_model(logger=self.logger)

        self.llm_models = {
            "chat": LLMModel(
                instance=model,
                required=True,
            ),
            "plan": LLMModel(
                instance=model,
                required=True,
            ),
            # Argument binding has its own role so a stronger model can be
            # used for the picker without changing chat/plan.
            "tool_picker": LLMModel(
                instance=model,
                required=True,
            ),
            "guard": LLMModel(
                instance=model,
                required=False,
                modifiable=False,
            ),
            # Embeddings for querying curated vector stores (ADR-0029).  The
            # role is optional and read like every other role from the
            # generated `KLEA_AGENT_EMBEDDING_MODEL` env field; its empty
            # default leaves it unconfigured, so startup keeps working while
            # no vector store is wired in.
            "embedding": LLMModel(
                instance=model,
                required=False,
            ),
        }

    @override
    def get_allowed_msgpack_modules(self) -> list[type | tuple[str, ...]]:
        """Extend base allowlist with Agent-specific checkpointed schemas.

        Mirrors ``rag_pkg/klea_rag/rag.py:get_allowed_msgpack_modules``  ---  the
        base list (``TokenUsage``, ``ToolCallSchema``, ``CallToolResult``, ...)
        is extended with schemas that are stored in the checkpoint.  The base
        already probes for ``AudioContent``/``McpCallToolResult``.
        """
        base = super().get_allowed_msgpack_modules()
        return base + [
            StoreClaimSource,
            ClaimVerification,
            StepEvidence,
            StepEvidenceHit,
            StepEvidenceRecord,
            CodeSchema,
            StepSchema,
            StepOutput,
            PlanSchema,
            PlanRevision,
            AbandonedPlanEvidence,
            ContinuationEvidence,
            ContinuationStepEvidence,
            GoalSchema,
            ArtefactSchema,
            Discovery,
            Mode,
            PlannerOutput,
            PlannerPlanSchema,
            ReasoningSchema,
            RouteSchema,
            StepEvaluation,
            EvaluationSchema,
        ]

    @override
    def _configure_resources(self) -> None:
        """Configure MCP servers and a default domain.

        Merges the external MCP server (if any) with the bundled tools server
        into a single ``MCPConfig``, and sets up a single domain that includes
        both so tool descriptions are built correctly.  This mirrors the
        per-domain merging in ``rag_pkg/klea_rag/rag.py:_configure_resources``
        but with the agent's single ``code`` domain.  Retrieval is built from
        ``AppConfig.domains``: every configured domain contributes its vector
        and BM25 stores, description and filter fields to ``retriever_config``,
        which stays ``None`` when no domain is configured.
        """
        all_servers: dict[str, Any] = dict(self.app_config.mcp_servers)
        if bundled := self._bundled_server_config():
            all_servers["bundled"] = bundled
        else:
            self.logger.info("Bundled tools server disabled")

        self.mcp_config = MCPConfig(mcpServers=all_servers)
        self.domain_mcp_configs = {"code": MCPConfig(mcpServers=all_servers)}

        domain_stores = {
            name: inf.model_dump(
                include={
                    "vector_stores",
                    "bm25_stores",
                    "description",
                    "filter_fields",
                }
            )
            for name, inf in self.app_config.domains.items()
        }
        self.logger.debug(f"{domain_stores = }")
        self.retriever_config = (
            RetrieverConfig(domains=domain_stores) if domain_stores else None
        )

    @override
    async def _get_mcp_tools(self) -> None:
        """Fetch the MCP tools, then add the agent-local skill tool.

        The skill activation tool cannot live on the bundled MCP server: that
        server runs as a separate process and cannot write the checkpointed
        state, so a body it loaded would never reach the Planner.  Registering
        it here, after ``_build_tools_info``, puts it in the same catalogue as
        the server tools, so the Planner is told about it, the picker may bind
        it and the access-level and disabled-server filters treat it like any
        other read-only tool (ADR-0063).
        """
        await super()._get_mcp_tools()
        tools_info = getattr(self, "tools_info", None)
        if not isinstance(tools_info, dict):
            tools_info = {}
            self.tools_info = tools_info
        register_agent_tools(tools_info)

    def _skill_limits(self) -> tuple[int, int]:
        """Return the configured ``(max_loaded, body_char_limit)`` skill caps.

        Reads ``app_config.general.skills`` (ADR-0063 caps); guarded like the
        other ``app_config`` reads so the graph also compiles without a full
        setup.

        :returns: The load cap and the per-body character budget.
        """
        general = getattr(getattr(self, "app_config", None), "general", None)
        skills = getattr(general, "skills", None)
        max_loaded = int(getattr(skills, "max_loaded", DEFAULT_MAX_LOADED))
        body_char_limit = int(
            getattr(skills, "body_char_limit", DEFAULT_BODY_CHAR_LIMIT)
        )
        return max_loaded, body_char_limit

    def _activate_skill_item(
        self, discovery: Discovery, state: KleaAgentState, name: str
    ) -> DiscoveryItem:
        """Activate *name* and append it to *discovery*.

        Shared by the ``activate_skill`` dispatch and
        :meth:`_record_skill_activation`.  The shared loader applies the name
        rules, bounds the body with ``general.skills.body_char_limit`` and tags
        the item ``origin="skill"``; ``general.skills.max_loaded`` caps how many
        bodies the session carries (ADR-0063).

        :param discovery: The working discovery whose ``items`` are extended.
        :param state: Current graph state (supplies the project root).
        :param name: Skill name to activate.
        :returns: The appended (or already present) skill item.
        :raises SkillValidationError: When the name is unknown, the session
            already holds the configured number of skills, or the skill file
            cannot be read.
        """
        max_loaded, body_char_limit = self._skill_limits()
        return add_skill_item(
            discovery,
            name,
            project_root=getattr(state, "project_root", "") or None,
            max_loaded=max_loaded,
            body_char_limit=body_char_limit,
        )

    def _record_skill_activation(
        self, state: KleaAgentState, name: str
    ) -> dict[str, Any]:
        """Append an activated skill to the session's discovery.

        The state-writing half of the agent-local skill tool: the shared loader
        bounds the body and tags it ``origin="skill"``, and this appends the
        returned item to ``discovery_persistent`` so the Planner and the
        reasoning nodes see the guidance on the next turn.  A fresh
        :class:`Discovery` is built from the current items, so the
        checkpointed object is never mutated in place.

        :param state: Current graph state.
        :param name: Skill name to activate.
        :returns: State updates carrying the new ``discovery_persistent``.
        :raises SkillValidationError: When the name is unknown, the session
            already holds the configured number of skills, or the skill file
            cannot be read.
        """
        current = getattr(state, "discovery_persistent", None)
        discovery = Discovery(items=list(getattr(current, "items", None) or []))
        item = self._activate_skill_item(discovery, state, name)
        self.logger.debug(
            f"skill activation recorded via {SKILL_TOOL_NAME}: "
            f"{item.source = }, {len(discovery.items) = }"
        )
        return {"discovery_persistent": discovery}

    async def _run_tools_with_skills(self, state: KleaAgentState) -> dict[str, Any]:
        """Run the bound batch, serving agent-local skill calls in process.

        ``activate_skill`` is disclosed to the Planner in ``tools_info`` but is
        not an MCP tool: the bundled tool server runs as a separate process and
        cannot write this graph's checkpointed state, so dispatching the call to
        the MCP client would leave the skill body out of
        ``discovery_persistent`` and the Planner would never see it.  The call
        is therefore served here, through the same loader ``/skills load``
        uses, and the returned item is appended to the session discovery.

        A batch with no skill call is handed to the caller node unchanged.  In
        a mixed batch only the remaining calls are dispatched, so
        :meth:`_record_tool_round` still attributes every result to the call and
        step it came from.

        :param state: Current graph state (carries the bound ``tool_calls``).
        :returns: The caller node's updates, extended with the skill results.
        """
        calls = list(getattr(state, "tool_calls", None) or [])
        skill_indexes = {
            index
            for index, call in enumerate(calls)
            if str(getattr(call, "tool", "")).strip() == SKILL_TOOL_NAME
        }
        if not skill_indexes:
            return await self._tools_caller_node.execute(state)

        self.logger.debug(
            f"serving {len(skill_indexes)} agent-local skill call(s) in process"
        )
        skill_calls = [
            call for index, call in enumerate(calls) if index in skill_indexes
        ]
        remote_calls = [
            call for index, call in enumerate(calls) if index not in skill_indexes
        ]

        updates: dict[str, Any] = {}
        if remote_calls:
            remote_state = state.model_copy(update={"tool_calls": remote_calls})
            updates = dict(await self._tools_caller_node.execute(remote_state) or {})

        current = getattr(state, "discovery_persistent", None)
        discovery = Discovery(items=list(getattr(current, "items", None) or []))
        results: list[CallToolResult] = []
        for call in skill_calls:
            args = getattr(call, "args", None)
            name = ""
            if isinstance(args, dict):
                name = str(args.get("name", "")).strip()
            try:
                if not name:
                    raise SkillValidationError(
                        "activate_skill needs a non-empty 'name' argument"
                    )
                item = self._activate_skill_item(discovery, state, name)
            except SkillValidationError as exc:
                self.logger.warning(f"activate_skill failed: {exc}")
                text = str(exc)
                is_error = True
            else:
                text = (
                    f"Activated skill '{item.source}'; its instructions are now "
                    "part of this session's discovery."
                )
                is_error = False
            results.append(
                CallToolResult(
                    content=[TextContent(type="text", text=text)],
                    structured_content=None,
                    meta=None,
                    is_error=is_error,
                )
            )

        # Record the served calls exactly like a dispatched round, seeded with
        # the remote half's updates so the step outputs and retry counts stay
        # complete.
        local_state = state.model_copy(
            update={
                "tool_calls": skill_calls,
                "step_outputs": updates.get(
                    "step_outputs", getattr(state, "step_outputs", None)
                ),
                "tool_retry_counts": updates.get(
                    "tool_retry_counts", getattr(state, "tool_retry_counts", None)
                ),
            }
        )
        local_updates = dict(self._record_tool_round(local_state, results) or {})
        reasons = [
            str(updates.get("replan_reason") or ""),
            str(local_updates.get("replan_reason") or ""),
        ]
        merged: dict[str, Any] = {
            **updates,
            **local_updates,
            "tool_results": [*(updates.get("tool_results") or []), *results],
            "replan_reason": "\n".join(reason for reason in reasons if reason),
            "discovery_persistent": discovery,
        }
        self.logger.debug(
            f"agent-local skill round served: {len(results) = }, "
            f"{len(discovery.items) = }"
        )
        return merged

    @override
    async def _pre_graph(self) -> None:
        """Hook before graph compilation  ---  parity with RAG.

        Currently a no-op; reserved for wiring that depends on the MCP client
        but must happen before ``_create_graph`` (e.g. future retrieval setup).
        """

    async def get_graph(self):
        """Setup and return the compiled graph (helper for tests/docs)."""
        await self.setup()
        return self.graph

    async def _route_decision_router(self, state: KleaAgentState) -> str:
        """Return the entry route (``chat``, ``task`` or ``continue``).

        A Planner ``chat`` status is a forced re-entry: the router's first pass
        called the request ``task`` but the Planner recognised it as
        conversational.  In that case the route is always ``chat``, regardless
        of the stale ``state.route`` from the first pass, so the forced
        RouteDecision answers and the run cannot loop back to the Planner.
        """
        if state.plan.status == "chat":
            return "chat"
        return state.route.route

    async def _planner_router(self, state: KleaAgentState) -> str:
        """Route on the Planner's ``plan.status`` and the step kind (ADR-0035).

        ``unplannable`` -> failure answer; ``chat`` -> back to the entry router,
        which is forced to answer as chat from conversation history (the request
        is not a task); ``needs_input`` -> the HITL input node asks the blocked
        steps' questions (ADR-0046); ``completed`` (all steps already done) ->
        answer; otherwise (``in_progress``) -> dispatch the next runnable step by
        ``kind`` (ADR-0041): a ``review`` step pauses for human review
        (ADR-0051), ``tool``/``reasoning`` execute.  An ``in_progress`` plan
        with no runnable step is routed back to the Planner (``need_replan``)
        so it can resolve or re-author the blocking step, or to the answer when
        every step is already resolved; only a structurally empty plan fails.
        """
        status = state.plan.status
        if status == "unplannable":
            self.logger.debug("Routing: unplannable -> failure")
            return "failure"
        if status == "chat":
            self.logger.debug("Routing: chat -> chat")
            return "chat"
        if status == "needs_input":
            self.logger.debug("Routing: needs_input -> needs_input")
            return "needs_input"
        if status == "completed":
            self.logger.debug("Routing: completed -> plan_done")
            return "plan_done"
        if state.plan.current_step() is not None:
            self.logger.debug("Routing: _next_dispatch")
            return self._next_dispatch(state)

        # No runnable step is left.  An in_progress plan is not a failure just
        # because its frontier is empty: the Planner is the sole authority over
        # the plan, so a blocked one goes back to it for a revision, and a
        # fully resolved one proceeds to the answer.
        steps = state.plan.step_list
        if any(step.status == "failed" for step in steps) and any(
            step.status == "pending" for step in steps
        ):
            self.logger.debug("Routing: failed step blocks pending work -> need_replan")
            return "need_replan"
        if any(step.status == "pending" for step in steps):
            self.logger.debug(
                "Routing: pending work with empty frontier -> need_replan"
            )
            return "need_replan"
        if not steps:
            self.logger.debug("Routing: empty plan -> failure")
            return "failure"

        self.logger.debug("Routing: all steps resolved -> plan_done")
        return "plan_done"

    async def _await_human_router(self, state: KleaAgentState) -> str:
        """Route after a HITL fact request: back to the Planner, or cancel.

        Used by the ``needs_input`` input node (ADR-0046).  A cancel sets
        ``plan.status == "user_cancelled"``; the supplied fact otherwise
        resumes the same run at the Planner, which finalises the plan.
        """
        if state.plan.status == "user_cancelled":
            return "cancelled"
        return "planner"

    async def _review_router(self, state: KleaAgentState) -> str:
        """Route after plan review (ADR-0046/ADR-0051).

        An approval marks the review step(s) at the frontier ``done`` and
        dispatches straight into the execution loop by step kind (or to the
        answer when no step remains); a revision leaves the review step pending
        and returns to the Planner with the feedback; a cancel is terminal.
        """
        if state.plan.status == "user_cancelled":
            return "cancelled"
        # A revision writes ``human_feedback`` (approve clears it); an approval
        # resolves the frontier review step(s), so the next frontier head may
        # be an executing step or a further review step.
        if state.human_feedback:
            return "planner"
        if state.plan.current_step() is None:
            return "plan_done"
        return self._next_dispatch(state)

    @staticmethod
    def _step_kind(state: KleaAgentState) -> str:
        """Return the batch's dispatch label: ``tool`` | ``reasoning`` | ``review``.

        Uses the maximal same-kind prefix of the frontier (ADR-0041); a missing
        batch defaults to ``tool``: the picker then has nothing to bind and
        escalates, which is harmless.
        """
        batch = state.plan.next_batch()
        return batch[0].kind if batch else "tool"

    def _next_dispatch(self, state: KleaAgentState) -> str:
        """Return the dispatch label for the next batch.

        Like :meth:`_step_kind`, but a **trailing** review (a review step with
        no pending non-review step after it) is resolved to ``plan_done``
        instead of dispatching to the review node.  A review only approves work
        that runs after it, so a trailing one gates nothing; the Planner's
        validator rejects it, but a model can still emit one after the
        validation retries are exhausted, and pausing on it would be pointless.
        Resolving it matches what approving it would do.
        """
        batch = state.plan.next_batch()
        if batch and batch[0].kind == "review":
            gate = batch[0].step_number
            if not any(
                other.kind != "review"
                and other.status == "pending"
                and other.step_number > gate
                for other in state.plan.step_list
            ):
                self.logger.warning(
                    "Review step %d has no pending work after it; resolving it "
                    "and proceeding to the answer",
                    gate,
                )
                return "plan_done"
        return self._step_kind(state)

    async def _evaluation_router(self, state: KleaAgentState) -> str:
        """Route on the Evaluator's plan updates (ADR-0041).

        The Evaluator applies the per-step verdicts and the overall outcome and
        leaves the plan in a routing state: ``completed`` -> answer,
        ``aborted`` -> failure answer, a ``replan_reason`` -> Planner, otherwise
        continue with the next runnable step by ``kind``.
        """
        if state.plan.status == "completed":
            return "plan_done"
        if state.plan.status == "aborted":
            return "abort"
        if state.replan_reason:
            return "need_replan"
        return self._next_dispatch(state)

    @staticmethod
    def _has_unbound_batch_steps(state: KleaAgentState) -> bool:
        """Return whether the current batch still has a step to bind.

        :param state: Current graph state.
        :returns: True when a pending batch step has no bound call yet.
        """
        plan = getattr(state, "plan", None)
        if plan is None or not hasattr(plan, "next_batch"):
            return False
        batch = plan.next_batch(MAX_BATCH_STEPS)
        if not batch:
            return False
        bound = {
            int(getattr(call, "step", 0) or 0)
            for call in (getattr(state, "binding_calls", None) or [])
            if str(getattr(call, "tool", "") or "").strip()
        }
        return any(step.step_number not in bound for step in batch)

    async def _picker_router(self, state: KleaAgentState) -> str:
        """Route after the tool-call binder (ADR-0035/ADR-0041).

        A usable selection either binds the next tool-set group or is
        dispatched once every batch step is bound.  A *deliberate* failure --
        no usable call but an explicit reason (a single empty-name call carrying
        ``reason``) -- goes straight to the Planner; the binder has already
        recorded the synthetic observation and ``replan_reason``.  An
        empty/malformed selection with no reason is an emission glitch: it is
        retried a bounded number of times, then escalated to the Planner.

        Unknown-but-non-empty names are not retried here: they reach dispatch,
        which reports a clear error that Triage acts on.

        :returns: ``bind_next`` | ``dispatch`` | ``replan`` | ``retry_picker``.
        """
        usable = any(tc.tool.strip() for tc in state.tool_calls)
        if usable:
            if self._has_unbound_batch_steps(state):
                return "bind_next"
            return "dispatch"
        deliberate = any(
            tc.reason.strip() for tc in state.tool_calls if not tc.tool.strip()
        )
        if deliberate:
            return "replan"
        if state.picker_attempts <= self._max_picker_retries:
            return "retry_picker"
        return "replan"

    def _scientific_mode(self, state) -> bool:
        """Return True when the resolved mode is scientific."""
        self.logger.debug(
            f"{getattr(getattr(state, 'mode', None), 'resolved', 'general') = }"
        )
        return (
            getattr(getattr(state, "mode", None), "resolved", "general") == "scientific"
        )

    @staticmethod
    def _has_runnable_batch(state) -> bool:
        """Return True when the plan currently hands out a runnable batch.

        Used to tell the pre-plan ``Retrieving evidence`` call (no runnable
        step, right after ``Resetting state``) from a scientific-mode gate
        entry, which always carries a batch.

        :param state: Current graph state.
        :returns: True when ``plan.next_batch(MAX_BATCH_STEPS)`` is non-empty.
        """
        plan = getattr(state, "plan", None)
        if plan is None or not hasattr(plan, "next_batch"):
            return False
        return bool(plan.next_batch(MAX_BATCH_STEPS))

    def _reset_router(self, state) -> str:
        """Route after ``Resetting state``: pre-plan coverage or the Planner.

        Scientific mode runs the deterministic pre-plan ``Retrieving evidence``
        coverage call before planning (ADR-0065, section 9.2); the general path
        goes straight to the Planner.

        :param state: Current graph state.
        :returns: The ``Retrieving evidence`` label in scientific mode, or the
            ``Planning`` label otherwise.
        """
        if self._scientific_mode(state):
            self.logger.debug("Routing: scientific pre-plan coverage")
            return self._retrieving_evidence_node.label
        return self._planner_node.label

    def _plan_needs_input(self, state) -> bool:
        """Return True when the plan is blocked awaiting a user-supplied fact.

        ``Verifying claims`` and ``Retrieving evidence`` raise the
        deterministic cannot-ground ask by writing ``plan.status =
        "needs_input"`` (ADR-0065).  The status must survive to the input HITL
        instead of being read as a finished plan.
        """
        plan = getattr(state, "plan", None)
        status = str(getattr(plan, "status", "") or "")
        return status == "needs_input"

    async def _planner_execution_router(self, state) -> str:
        target = await self._planner_router(state)
        if target in ("tool", "reasoning") and self._scientific_mode(state):
            self.logger.debug(f"{target = }")
            return self._retrieving_evidence_node.label
        return target

    async def _review_execution_router(self, state) -> str:
        target = await self._review_router(state)
        if target in ("tool", "reasoning") and self._scientific_mode(state):
            self.logger.debug(f"{target = }")
            return self._retrieving_evidence_node.label
        return target

    async def _evaluation_execution_router(self, state) -> str:
        target = await self._evaluation_router(state)
        if target in ("tool", "reasoning") and self._scientific_mode(state):
            self.logger.debug(f"{target = }")
            return self._retrieving_evidence_node.label
        if target != "needs_input" and self._plan_needs_input(state):
            return "needs_input"
        return target

    def _evidence_router(self, state) -> str:
        """Route after ``Retrieving evidence``: pre-plan to Planner, else by kind.

        The deterministic pre-plan corpus coverage call (scientific mode with
        no runnable batch) returns to ``Planning``; every other entry is a
        scientific-mode gate with a batch and dispatches by step kind.

        :param state: Current graph state.
        :returns: ``planner`` for the pre-plan call, otherwise ``reasoning`` or
            ``tool`` for the batch's step kind.
        """
        if self._scientific_mode(state) and not self._has_runnable_batch(state):
            self.logger.debug("Routing: pre-plan corpus coverage -> planner")
            return "planner"
        kind = self._step_kind(state)
        if kind == "reasoning":
            return "reasoning"
        return "tool"

    def _claims_router(self, state) -> str:
        """Route after ``Verifying claims`` (ADR-0065).

        The verifier may reclassify a plan step's document requirement in
        either direction and flags a disputed step on a stored claim record's
        ``requirement_dispute`` field.  While such a step still has a
        re-retrieval left, control returns to ``Retrieving evidence`` so it can
        consume the flag and reclassify; otherwise, and whenever the
        deterministic cannot-ground ask has already blocked the plan
        (``needs_input``), control falls through to ``Evaluating`` unchanged.

        :param state: Current graph state.
        :returns: The ``Retrieving evidence`` label for a disputed under-cap
            round, or the ``Evaluating`` label otherwise.
        """
        if self._plan_needs_input(state):
            return self._op_evaluator_node.label
        # Imported here to match ``_cannot_ground_ask`` and avoid a cycle.
        from klea_agent.nodes.retrieving_evidence import MAX_RETRIEVALS

        plan = getattr(state, "plan", None)
        if plan is None or not hasattr(plan, "next_batch"):
            return self._op_evaluator_node.label
        records_by_step = getattr(state, "claim_verification", None) or {}
        step_records = getattr(state, "step_evidence", None) or {}
        for step in plan.next_batch(MAX_BATCH_STEPS):
            step_number = int(getattr(step, "step_number", 0) or 0)
            disputed = any(
                str(getattr(record, "requirement_dispute", "") or "")
                for record in (records_by_step.get(step_number) or [])
            )
            if not disputed:
                continue
            attempts = int(getattr(step_records.get(step_number), "attempts", 0) or 0)
            if attempts < MAX_RETRIEVALS:
                self.logger.debug(
                    "Routing: disputed requirement for step %d -> %s",
                    step_number,
                    self._retrieving_evidence_node.label,
                )
                return self._retrieving_evidence_node.label
        return self._op_evaluator_node.label

    async def _triage_router(self, state) -> str:
        """Wrap the triage node's router and gate the evaluate outcome."""
        target = await self._triage_router_node.execute(state)
        if target == "evaluate" and self._scientific_mode(state):
            self.logger.debug(f"{target = }")
            return self._verifying_claims_node.label
        return target

    def _reasoning_router(self, state) -> str:
        """Send reasoning output through the claim gate when scientific."""
        if self._scientific_mode(state):
            self.logger.debug("reasoning claim gate active")
            return self._verifying_claims_node.label
        return "evaluate"

    async def _mode_router_node(self, state: KleaAgentState) -> str:
        """Route mode decision: proceed normally or inform (ADR-0030).

        ``mode.note`` is only set when a requested mode cannot run (e.g.
        Scientific mode without a curated knowledge source), so returning
        ``"inform"`` routes to the terminal ModeInformer node instead of
        silently downgrading to an unverified answer.
        """
        return "inform" if state.mode.note else "proceed"

    async def _command_router(self, state: KleaAgentState) -> str:
        """Route a command query to the command node (ADR-0047).

        A single decision: a query with a leading ``/`` (command syntax) goes
        to the command node, which validates and dispatches or rejects;
        anything else continues to the normal path.  Delegates to
        :func:`command_query_router`.

        :returns: ``"command"`` or ``"continue"``.
        """
        return command_query_router(state)

    @override
    def context_snapshot(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Surface the operating mode as a ``context`` event.

        The session context is a projection of the checkpointed state
        written by :class:`ModeDecision` at task entry (ADR-0032): the
        graph streamer publishes it (change-deduped) on the ``values``
        channel, so the frontend can render the active mode, its assurance
        label, and any explanation note.  Full verification/assurance
        enforcement is deferred to the ADR-0029 phase; the label is always
        ``unverified`` until then.

        ``requested`` is included because ``Mode`` is a whole-object
        field (no reducer): after a page reload the web UI's
        ``query_extra`` is empty, so the next query would send
        ``requested=general`` and silently overwrite/ reset the
        checkpointed mode back to general.  Hydration restores
        ``requested`` into the selector, keeping the re-request aligned
        with the user's last intent.

        ``access_level`` (the effective tool access level, ADR-0037) is
        projected for the same reason: it is a plain state field, so an
        empty re-request would otherwise fall back to the config default
        and change the level on the next query.

        :param state: The per-superstep state snapshot (a dict).
        :returns: ``{"mode", "requested", "assurance", "note",
            "access_level", "project_root"}`` for the frontend.
        """
        mode_data = state.get("mode", {})
        if not isinstance(mode_data, dict):
            mode_data = getattr(mode_data, "model_dump", dict)()
        return {
            "mode": mode_data.get("resolved", "general"),
            "requested": mode_data.get("requested", "general"),
            "assurance": mode_data.get("assurance", "unverified"),
            "note": mode_data.get("note", ""),
            "access_level": state.get("access_level", "full"),
            "project_root": state.get("project_root", ""),
        }

    def _record_tool_round(
        self,
        state: KleaAgentState,
        results: list[CallToolResult],
    ) -> dict[str, Any]:
        """Record a dispatched tool round: retry counter + per-step outputs.

        Passed as the tool caller's ``post_dispatch`` callback.  A round is one
        ToolsPicker -> ToolsCaller dispatch (it may contain several parallel
        tool calls).  Updates the ADaPT per-step retry counter (a
        conditional-edge router cannot update state, so the counter is
        maintained here and :class:`TriageRouter` reads it to decide retry vs
        replan; incremented on any ``is_error`` result and cleared when the
        round (ADR-0035), appends the round's results to
        ``step_outputs`` as :class:`StepOutput` entries (tool name + call
        signature) so the Evaluator and Planner see every
        observation for the step (bounded to the most recent
        ``MAX_STEP_RESULTS``).  Each
        result is recorded under its call's originating step (``call.step``),
        so a batch spanning several steps stays attributed correctly
        (ADR-0041).

        It also maintains ``replan_reason``: a batch with an ``is_error``
        result records every failed call (tool, path/URI arguments and error)
        as the unified reason the Planner may be re-entered with, and a clean
        batch clears it (progress), so a stale tool error cannot mislead a
        later replan.

        On a clean batch, the step's earlier errored entries are pruned before
        the new results are appended: once a call succeeds, its superseded
        failures are no longer evidence and would otherwise confuse the
        Evaluator and the answer synthesis.  The failures remain in
        ``messages`` and the node stream.

        :param state: Current graph state.
        :param results: Tool call results (one per call in ``tool_calls``).
        :returns: State updates carrying the updated retry counts, outputs and
            the replan reason.
        """
        counts = update_tool_retry_counts(state, results)
        default_step = current_step_key(state)
        calls = getattr(state, "tool_calls", [])
        outputs = dict(state.step_outputs or {})
        # Attribute each result to its call's originating step (``call.step``,
        # set by the picker) so a batch spanning several steps records each
        # observation under the right step (ADR-0041); fall back to the current
        # step when the call carries none.
        for i, result in enumerate(results):
            call = calls[i] if i < len(calls) else None
            step = int(getattr(call, "step", 0) or 0) or default_step
            entry = StepOutput(
                result=result,
                tool=call.tool if call is not None else "",
                signature=(
                    format_call_signature(call.tool, call.args)
                    if call is not None
                    else ""
                ),
            )
            prior = outputs.get(step, [])
            if not getattr(result, "is_error", False):
                # Progress on this step: drop its earlier errored entries.
                prior = [e for e in prior if not e.is_error]
            outputs[step] = [*prior, entry][-self.MAX_STEP_RESULTS :]
        has_error = any(getattr(r, "is_error", False) for r in results)
        # A failed batch feeds the Planner's unified replan reason; a clean
        # batch clears it (progress), so a stale tool error cannot mislead a
        # later replan (ADR-0035 update 2026-09-19).
        replan_reason = (
            (tool_call_errors(calls, results) or "a tool call failed")
            if has_error
            else ""
        )
        self.logger.debug(
            f"{counts = }\n{outputs.keys() = }\n{has_error = }\n{replan_reason = }"
        )
        return {
            "tool_retry_counts": counts,
            "step_outputs": outputs,
            "replan_reason": replan_reason,
            # The batch's bindings are consumed by this dispatch; the next
            # batch (or a Triage retry) starts a fresh binding round.
            "binding_calls": [],
        }

    def _record_picker_failure(
        self, state: KleaAgentState, reason: str
    ) -> dict[str, Any]:
        """Record a deliberate picker failure as a synthetic tool result.

        Passed as the shared :class:`ToolsPicker`'s ``on_unusable`` callback.
        When the picker returns no usable call but explains why (a single
        empty-name call carrying a ``reason``), that reason becomes an
        ``is_error`` :class:`CallToolResult` observation for the current step
        and the unified ``replan_reason``.  The picker router then sends the
        round straight to the Planner, bypassing the caller (which would
        otherwise overwrite ``tool_results`` with an empty batch and clear the
        reason), so the Planner sees a concrete failure instead of silence.

        :param state: Current graph state.
        :param reason: The picker's explanation (non-empty).
        :returns: State updates carrying the synthetic observation and reason.
        """
        step = current_step_key(state)
        synthetic = CallToolResult(
            content=[TextContent(type="text", text=reason)],
            structured_content=None,
            meta=None,
            is_error=True,
        )
        outputs = dict(state.step_outputs or {})
        entry = StepOutput(result=synthetic, tool="")
        outputs[step] = [*outputs.get(step, []), entry][-self.MAX_STEP_RESULTS :]
        self.logger.debug(
            f"picker failure recorded: {step = }\n{reason = }\n{len(outputs[step]) = }"
        )
        return {
            "tool_results": [synthetic],
            "step_outputs": outputs,
            "replan_reason": reason,
        }

    async def _create_graph(self):
        """Create the LangGraph"""
        self.workflow = StateGraph(KleaAgentState, context_schema=KleaRunContext)

        self._init_graph_state_node = InitGraphState(
            logger=self.logger, label="Initializing"
        )
        self.workflow.add_node(
            self._init_graph_state_node.label, self._init_graph_state_node.execute
        )

        # Operating mode (ADR-0030): decide at task entry, before any work.
        self.logger.debug("resolving scientific-mode source availability")
        # Scientific mode needs a configured catalogue plus at least one usable
        # retrieval backend: the vector stores (``stores``) or the BM25 stores.
        # BM25 needs no embedding model, so a BM25-only deployment still
        # qualifies; ``getattr`` keeps a build without that attribute working
        # (it then falls back to the vector-store check alone).  With neither
        # backend a scientific request routes to the informing node instead of
        # silently downgrading to an unverified answer.
        source_available = self.retriever_config is not None and (
            self.stores is not None or getattr(self, "bm25_stores", None) is not None
        )
        self._mode_decision_node = ModeDecision(
            logger=self.logger,
            label="Determining mode",
            source_available=source_available,
        )
        self.workflow.add_node(
            self._mode_decision_node.label, self._mode_decision_node.execute
        )
        self._mode_informer_node = ModeInformer(
            logger=self.logger, label="Informing about mode"
        )
        self.workflow.add_node(
            self._mode_informer_node.label, self._mode_informer_node.execute
        )

        # Session commands (ADR-0047): the user-invoked counterpart of the tool
        # picker/caller.  A known server-side ``/command`` runs in this node and
        # ends the run; it reuses the inspect stream contract for provenance.
        # Operator-disabled commands (ADR-0047): guarded like the other
        # ``app_config`` reads so the graph also compiles without a full setup.
        general = getattr(getattr(self, "app_config", None), "general", None)
        commands_config = getattr(general, "commands", None)
        disabled_commands = list(getattr(commands_config, "disabled", []) or [])
        # Conversation-memory tuning (ADR-0018); guarded like the reads above.
        memory_config = getattr(general, "memory", None)
        summarisation_threshold_chars = int(
            getattr(memory_config, "summarisation_threshold_chars", 40_000)
        )
        num_history_chars = int(getattr(memory_config, "num_history_chars", 20_000))
        #: The app's command catalogue (ADR-0047); read by the ``GET /commands``
        #: endpoint via ``app.state.graph``.
        mcp_servers = (
            list(self.mcp_config.mcpServers.keys())
            if self.mcp_config is not None and self.mcp_config.mcpServers
            else []
        )
        mcp_tools = [
            name for domain_tools in self.tools_info.values() for name in domain_tools
        ]
        self.command_registry, self._command_handlers = build_agent_commands(
            source_available=source_available,
            disabled=disabled_commands,
            memory=self.memory,
            mcp_servers=mcp_servers,
            mcp_tools=mcp_tools,
        )
        self._command_node = CommandNode(
            logger=self.logger,
            label="Running command",
            registry=self.command_registry,
            handlers=self._command_handlers,
        )
        self.workflow.add_node(self._command_node.label, self._command_node.execute)

        # Guard nodes
        self._guard_node = GuardNode(
            logger=self.logger,
            label="Checking safety",
            llm_models=self.llm_models,
            memory=self.memory,
        )
        self.workflow.add_node(self._guard_node.label, self._guard_node.execute)

        self._guard_router_node = GuardRouterNode(
            logger=self.logger, label="Routing safety"
        )

        self._decline_to_answer_node = FixedAnswer(
            logger=self.logger,
            label="Declining query",
            state_attr="message_for_user",
            message="I cannot respond to this query. Please try another.",
        )
        self.workflow.add_node(
            self._decline_to_answer_node.label, self._decline_to_answer_node.execute
        )

        # Entry router (ADR-0035): narrow, fail-closed ``chat`` vs ``task``.
        # It answers ``chat`` inline; ``task`` goes to the Planner.  It reads
        # conversation history for follow-ups and continuity.
        self._route_decision_node = RouteDecision(
            logger=self.logger,
            label="Deciding route",
            llm_models=self.llm_models,
            memory=self.memory,
        )
        self.workflow.add_node(
            self._route_decision_node.label, self._route_decision_node.execute
        )
        self._reset_state_node = ResetState(
            logger=self.logger,
            label="Resetting state",
        )
        self.workflow.add_node(
            self._reset_state_node.label, self._reset_state_node.execute
        )

        self.logger.debug("wiring scientific-mode nodes (ADR-0065)")
        # Scientific-mode nodes (ADR-0065): ``Retrieving evidence`` decides,
        # per routed step, whether evidence is required, the catalogue domain
        # and the query, and performs the lookup; ``Verifying claims`` writes
        # the per-claim verdicts after execution.  Both are registered once;
        # the mode gate that routes to them lives on the edges.
        from klea_agent.nodes.retrieving_evidence import RetrievingEvidence
        from klea_agent.nodes.verifying_claims import VerifyingClaims

        self._retrieving_evidence_node = RetrievingEvidence(
            logger=self.logger,
            label="Retrieving evidence",
            llm_models=self.llm_models,
            retriever_config=self.retriever_config,
            # ``getattr`` keeps a build without retrieval managers compiling.
            stores=getattr(self, "stores", None),
            bm25_stores=getattr(self, "bm25_stores", None),
        )
        self.workflow.add_node(
            self._retrieving_evidence_node.label,
            self._retrieving_evidence_node.execute,
        )
        self._verifying_claims_node = VerifyingClaims(
            logger=self.logger,
            label="Verifying claims",
            llm_models=self.llm_models,
        )
        self.workflow.add_node(
            self._verifying_claims_node.label, self._verifying_claims_node.execute
        )

        # Task path brain (ADR-0035): writes the immutable goal and the plan.
        # It reads conversation history so follow-ups and earlier failed plans
        # inform it, and never answers the user directly.
        self._planner_node = Planner(
            logger=self.logger,
            label="Planning",
            llm_models=self.llm_models,
            memory=self.memory,
            tools_info=self.tools_info,
        )
        # The binder narrows the shared picker to the Planner's chosen tools
        # (ADR-0035/ADR-0041).  ``tools_info`` is the per-domain description
        # map built by ``BaseLangGraph._build_tools_info`` before
        # ``_create_graph``; the subclass resolves its sibling ``prompts/``.
        self._tool_call_binder_node = ToolCallBinder(
            logger=self.logger,
            label="Binding tool calls",
            llm_models=self.llm_models,
            tools_info=self.tools_info,
            on_unusable=self._record_picker_failure,
        )
        self._tools_caller_node = AgentToolsCaller(
            logger=self.logger,
            label="Running tools",
            mcp_client=self.mcp_client,
            tool_infos=self._tools_by_name(),
            post_dispatch=self._record_tool_round,
            # Ask the user, per path, before a call touches a path outside the
            # project root (ADR-0007 update 2026-10-08).  RAG keeps the default
            # deny policy (it has no HITL interrupt path).
            permission_policy="ask",
            mcp_session_pool=self.mcp_session_pool,
            # Label each path-permission request with the plan step its call
            # serves, so the ask shows the work the path is wanted for (display
            # only; decisions still key on the path/directory).  A state with
            # no plan yields no summaries, so the ask renders unchanged.
            step_summary_getter=plan_step_summaries,
        )
        self._triage_router_node = TriageRouter(logger=self.logger, label="Triaging")
        self._op_evaluator_node = OperationalEvaluator(
            logger=self.logger,
            label="Evaluating",
            llm_models=self.llm_models,
        )
        # Reasoning steps (ADR-0035 update 2026-09-19): a plan step whose output
        # is a conclusion rather than a tool action.  It records the conclusion
        # as a step output (a ``str``) and hands off to the Evaluator.
        self._reasoning_node = ReasoningNode(
            logger=self.logger,
            label="Reasoning",
            llm_models=self.llm_models,
            memory=self.memory,
        )
        self._answer_from_results_node = AnswerFromResults(
            logger=self.logger,
            label="Composing answer",
            llm_models=self.llm_models,
        )
        self._answer_user_node = AnswerUser(
            logger=self.logger, label="Preparing response"
        )
        # The review progress digest (ADR-0051): a pure synthesis node that runs
        # immediately before each review gate.  It reads the work recorded since
        # the last review and calls no tools; the gate presents the digest.
        self._review_progress_node = ReviewProgress(
            logger=self.logger,
            label="Preparing review",
            llm_models=self.llm_models,
        )
        # Human-in-the-loop (ADR-0046): pause the run for human input and
        # resume the same execution.  The review instance captures plan
        # review; the input instance answers a Planner ``needs_input``
        # question.
        self._await_review_node = AwaitHuman(
            logger=self.logger,
            label="Awaiting review",
            kind="review",
        )
        self._await_input_node = AwaitHuman(
            logger=self.logger,
            label="Awaiting input",
            kind="input",
        )
        self._cancelled_answer_node = FixedAnswer(
            logger=self.logger,
            label="Cancelled",
            state_attr="message_for_user",
            message="Run cancelled.",
        )
        # Work-loop nodes: the shared picker/caller (ADR-0020) plus the
        # deterministic TriageRouter and the operational OperationalEvaluator
        # (ADR-0035).  Parallel tool calls are handled by
        # ``klea_utils/mcp/dispatch.py:dispatch_tool_calls`` via
        # ``asyncio.gather``.
        self.workflow.add_node(self._planner_node.label, self._planner_node.execute)
        self.workflow.add_node(
            self._tool_call_binder_node.label, self._tool_call_binder_node.execute
        )
        # The agent-local ``activate_skill`` tool is served in process before the
        # MCP dispatch (a stdio MCP server cannot write checkpointed state); a
        # batch without it delegates straight to the caller.
        self.workflow.add_node(
            self._tools_caller_node.label, self._run_tools_with_skills
        )
        self.workflow.add_node(self._reasoning_node.label, self._reasoning_node.execute)
        self.workflow.add_node(
            self._op_evaluator_node.label, self._op_evaluator_node.execute
        )
        self.workflow.add_node(
            self._review_progress_node.label, self._review_progress_node.execute
        )
        self.workflow.add_node(
            self._answer_from_results_node.label,
            self._answer_from_results_node.execute,
        )
        self.workflow.add_node(
            self._answer_user_node.label, self._answer_user_node.execute
        )
        self.workflow.add_node(
            self._await_review_node.label, self._await_review_node.execute
        )
        self.workflow.add_node(
            self._await_input_node.label, self._await_input_node.execute
        )
        self.workflow.add_node(
            self._cancelled_answer_node.label, self._cancelled_answer_node.execute
        )

        if self.memory:
            self._summarise_history_node = SummariseMemoryNode(
                logger=self.logger,
                label="Summarizing history",
                llm_models=self.llm_models,
                summarisation_threshold_chars=summarisation_threshold_chars,
                num_history_chars=num_history_chars,
            )
            self.workflow.add_node(
                self._summarise_history_node.label,
                self._summarise_history_node.execute,
            )
            # ``/compact`` handoff target: the same summariser forced past the
            # threshold (``0``), with a chat confirmation the automatic node
            # does not set.  Registered only when memory is on.
            self._compact_node = SummariseMemoryNode(
                logger=self.logger,
                label="Compacting memory",
                llm_models=self.llm_models,
                summarisation_threshold_chars=0,
                num_history_chars=num_history_chars,
                announce="Compacted the conversation memory.",
            )
            self.workflow.add_node(self._compact_node.label, self._compact_node.execute)
            self.workflow.add_edge(self._compact_node.label, END)

        self.workflow.add_edge(START, self._init_graph_state_node.label)
        # Session commands (ADR-0047): a known server-side ``/command`` runs in
        # the command node (which may hand off to another node before ending);
        # anything else continues to mode/guard/route.
        self.workflow.add_conditional_edges(
            self._init_graph_state_node.label,
            self._command_router,
            {
                "command": self._command_node.label,
                "continue": self._mode_decision_node.label,
            },
        )
        # A command may hand off to another node before the run ends: its
        # handler sets ``GraphCommandResult.route``, which the command node
        # writes to the transient ``command_route``; ``""`` is terminal (END).
        # ``/compact`` hands off to the compaction node when memory is on;
        # ``/init`` rejoins the normal path (mode/guard/route/planner) with a
        # synthesised query so the agent loop writes ``AGENTS.md``.
        # See ``devdocs/system/graph-routing.md``.
        command_routes: dict[Any, str] = {
            "": END,
            "init": self._mode_decision_node.label,
        }
        if self.memory:
            command_routes["compact"] = self._compact_node.label
        self.workflow.add_conditional_edges(
            self._command_node.label,
            command_route_router,
            command_routes,
        )
        # ADR-0030: a mode that cannot run (e.g. Scientific without a curated
        # source) is informed, not silently downgraded; proceed otherwise.
        self.workflow.add_conditional_edges(
            self._mode_decision_node.label,
            self._mode_router_node,
            {
                "proceed": self._guard_node.label,
                "inform": self._mode_informer_node.label,
            },
        )
        self.workflow.add_conditional_edges(
            self._guard_node.label,
            self._guard_router_node.execute,
            {
                "safe": self._route_decision_node.label,
                "unsafe": self._decline_to_answer_node.label,
            },
        )
        # Entry routing (ADR-0035): the narrow router answers ``chat`` inline
        # and hands ``task`` to the Planner.
        self.workflow.add_conditional_edges(
            self._route_decision_node.label,
            self._route_decision_router,
            {
                "chat": self._answer_user_node.label,
                "task": self._reset_state_node.label,
                "continue": self._reset_state_node.label,
            },
        )
        self.workflow.add_conditional_edges(
            self._reset_state_node.label,
            self._reset_router,
            {
                self._retrieving_evidence_node.label: (
                    self._retrieving_evidence_node.label
                ),
                self._planner_node.label: self._planner_node.label,
            },
        )
        # Planner routing (ADR-0035/ADR-0041): route on ``plan.status``; when
        # running, dispatch the next runnable step by its kind (tool -> picker,
        # reasoning -> ReasoningNode).  A ``chat`` status returns to the entry
        # router, which answers from conversation history (a misrouted
        # conversational turn, not a task).
        self.workflow.add_conditional_edges(
            self._planner_node.label,
            self._planner_execution_router,
            {
                self._retrieving_evidence_node.label: self._retrieving_evidence_node.label,
                "failure": self._answer_from_results_node.label,
                "review": self._review_progress_node.label,
                "needs_input": self._await_input_node.label,
                "plan_done": self._answer_from_results_node.label,
                "chat": self._route_decision_node.label,
                "tool": self._tool_call_binder_node.label,
                "reasoning": self._reasoning_node.label,
                "need_replan": self._planner_node.label,
            },
        )
        # The digest feeds the review gate (ADR-0051).  Both the Planner and
        # the Evaluator route a review through it, and a further gate reached
        # after an approval goes through it too, so every gate sees a digest of
        # the work since the previous review.
        self.workflow.add_edge(
            self._review_progress_node.label, self._await_review_node.label
        )
        # HITL (ADR-0046).  Review: an approval dispatches straight into the
        # execution loop (no Planner call), a revision returns to the Planner
        # with the feedback, and a cancel is terminal.  Input: the supplied
        self.workflow.add_conditional_edges(
            self._retrieving_evidence_node.label,
            self._evidence_router,
            {
                "planner": self._planner_node.label,
                "tool": self._tool_call_binder_node.label,
                "reasoning": self._reasoning_node.label,
            },
        )

        # fact returns to the Planner so it can finalise the plan.
        self.workflow.add_conditional_edges(
            self._await_review_node.label,
            self._review_execution_router,
            {
                self._retrieving_evidence_node.label: self._retrieving_evidence_node.label,
                "planner": self._planner_node.label,
                "tool": self._tool_call_binder_node.label,
                "reasoning": self._reasoning_node.label,
                "review": self._review_progress_node.label,
                "plan_done": self._answer_from_results_node.label,
                "cancelled": self._cancelled_answer_node.label,
            },
        )
        self.workflow.add_conditional_edges(
            self._await_input_node.label,
            self._await_human_router,
            {
                "planner": self._planner_node.label,
                "cancelled": self._cancelled_answer_node.label,
            },
        )
        self.workflow.add_edge(self._cancelled_answer_node.label, END)
        # The binder binds one tool-set group per invocation; `bind_next`
        # loops until every batch step is bound, then dispatch runs the
        # accumulated calls in parallel.  A deliberate failure (no usable call
        # but a reason) or an exhausted empty-selection retry escalates to the
        # Planner, bypassing the caller (which would dispatch nothing).
        self.workflow.add_conditional_edges(
            self._tool_call_binder_node.label,
            self._picker_router,
            {
                "bind_next": self._tool_call_binder_node.label,
                "dispatch": self._tools_caller_node.label,
                "retry_picker": self._tool_call_binder_node.label,
                "replan": self._planner_node.label,
            },
        )
        self.workflow.add_conditional_edges(
            self._tools_caller_node.label,
            self._triage_router,
            {
                "retry": self._tool_call_binder_node.label,
                "evaluate": self._op_evaluator_node.label,
                self._verifying_claims_node.label: self._verifying_claims_node.label,
                "replan": self._planner_node.label,
            },
        )
        # A reasoning step produces its conclusion and is judged like any other
        # step (no picker/caller).
        self.workflow.add_conditional_edges(
            self._reasoning_node.label,
            self._reasoning_router,
            {
                "evaluate": self._op_evaluator_node.label,
                self._verifying_claims_node.label: self._verifying_claims_node.label,
            },
        )

        self.workflow.add_conditional_edges(
            self._verifying_claims_node.label,
            self._claims_router,
            {
                self._retrieving_evidence_node.label: self._retrieving_evidence_node.label,
                self._op_evaluator_node.label: self._op_evaluator_node.label,
            },
        )
        self.workflow.add_conditional_edges(
            self._op_evaluator_node.label,
            self._evaluation_execution_router,
            {
                self._retrieving_evidence_node.label: self._retrieving_evidence_node.label,
                "tool": self._tool_call_binder_node.label,
                "reasoning": self._reasoning_node.label,
                "review": self._review_progress_node.label,
                "needs_input": self._await_input_node.label,
                "need_replan": self._planner_node.label,
                "plan_done": self._answer_from_results_node.label,
                "abort": self._answer_from_results_node.label,
            },
        )
        # Answer synthesis is separate from evaluation: the Evaluator judges,
        # AnswerFromResults generates the reply, AnswerUser delivers it.
        self.workflow.add_edge(
            self._answer_from_results_node.label, self._answer_user_node.label
        )
        if self.memory:
            self.workflow.add_edge(
                self._answer_user_node.label,
                self._summarise_history_node.label,
            )
            self.workflow.add_edge(self._summarise_history_node.label, END)
        else:
            self.workflow.add_edge(self._answer_user_node.label, END)
        self.workflow.add_edge(self._decline_to_answer_node.label, END)
        self.workflow.add_edge(self._mode_informer_node.label, END)

        if self.checkpointer:
            self.graph = self.workflow.compile(checkpointer=self.checkpointer)
        else:
            self.graph = self.workflow.compile()

        self._export_graph_png("klea-agent-lang-graph.png")
