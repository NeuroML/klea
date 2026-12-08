#!/usr/bin/env python3
"""
``Retrieving evidence`` node for scientific mode (ADR-0065).

This module implements Phase 2 of ``devdocs/system/scientific-mode-plan.md``.
For each executable plan step it is routed for, the node decides in one place
whether evidence is required, which configured stores-catalogue domain the
lookup is confined to, and the query.  It then performs one deterministic,
RRF-fused lookup and records the outcome as per-step evidence.

The node is not registered in the graph yet; that wiring is Phase 3, so this
module adds no node or edge registration.  It writes the per-step evidence,
the chosen domain, the query and the attempt/failure marker, and -- once the
re-retrieval cap is spent without a candidate -- the deterministic
cannot-ground ``needs_input`` ask (ADR-0065).  It never decides or records a
per-claim verification outcome: the sole writer of those outcomes is the
``Verifying claims`` node (ADR-0065).

See ``devdocs/adr/0065-scientific-evidence-and-claim-verification.md`` and
``devdocs/system/scientific-mode-plan.md``.

File: klea_agent/nodes/retrieving_evidence.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar

from klea_utils.nodes.base import BaseLLMNode
from klea_utils.stores.config import RetrieverConfig
from klea_utils.stores.utils import rrf_merge
from pydantic import BaseModel, Field, create_model

from ..schemas import KleaAgentState, StepEvidence

if TYPE_CHECKING:
    from klea_utils.stores.retrieval.bm25 import BM25RetrieverManager
    from klea_utils.stores.retrieval.vs import VSRetriever


logger = logging.getLogger(__name__)

__all__ = ["MAX_RETRIEVALS", "RetrievingEvidence"]

#: Maximum re-retrievals allowed per plan step before a step is recorded as an
#: evidence failure.  The node advances ``evidence_attempts`` on every failed
#: lookup and never records a pass once this cap is reached (ADR-0065).
MAX_RETRIEVALS = 2

#: Type of the deterministic lookup callable injected at construction.  It
#: receives the query and the catalogue domain and returns a list of
#: ``{"file_name", "headings"}`` hit dicts.  Injection lets tests patch the
#: lookup without touching the retriever backends.
LookupFn = Callable[..., list[dict[str, Any]]]


def _field(obj: Any, name: str, default: Any = None) -> Any:
    """Return *name* from a pydantic model or a plain mapping.

    :param obj: Object to read from (a model or a dict).
    :param name: Field/key name.
    :param default: Value returned when the field is absent.
    :returns: The field value, or *default*.
    """
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _catalogue_domains(
    retriever_config: RetrieverConfig | None,
) -> tuple[str, ...]:
    """Return the configured stores-catalogue domain names.

    :param retriever_config: The retriever configuration, if any.
    :returns: The domain names, or an empty tuple when none are configured.
    """
    if retriever_config is None or not retriever_config.domains:
        return ()
    return tuple(retriever_config.domains)


def _build_decision_model(domains: tuple[str, ...]) -> type[BaseModel]:
    """Build the structured decision schema for one node instance.

    The ``domain`` field is an ``enum.Enum`` over the configured catalogue
    domain keys, so the model can only ever choose one of the real domains and
    never free text.  When no catalogue is configured the field degrades to
    ``str``, because an enum with no members is not constructible.

    :param domains: The configured stores-catalogue domain names.
    :returns: A pydantic model class for the single constrained call.
    """
    domain_type: Any = str
    default_domain = ""
    if domains:
        # A str-backed enum constrains the field to the configured catalogue
        # keys without the dynamic ``Literal`` type form ty rejects.  An enum
        # with no members is not constructible, so it is only built here.
        domain_type = Enum(
            "CatalogueDomain",
            {name: name for name in domains},
            type=str,
        )
        default_domain = domains[0]
    return create_model(
        "EvidenceDecision",
        evidence_required=(
            bool,
            Field(
                default=False,
                description="True when the step needs supporting evidence",
            ),
        ),
        domain=(
            domain_type,
            Field(
                default=default_domain,
                description="Configured catalogue domain to confine the lookup to",
            ),
        ),
        query=(
            str,
            Field(
                default="",
                description="The lookup query for this step",
            ),
        ),
    )


def _resolve_step_number(state: Any) -> int:
    """Resolve the plan frontier: the next pending step's number.

    :param state: The graph state.
    :returns: The ``step_number`` of the first ``plan.step_list`` item whose
        ``status`` is ``"pending"``, or ``0`` when no frontier is resolvable.
    """
    steps = _field(_field(state, "plan"), "step_list", []) or []
    for step in steps:
        status = str(_field(step, "status", "") or "").strip().lower()
        if status != "pending":
            continue
        number = _field(step, "step_number")
        if isinstance(number, int) and not isinstance(number, bool):
            return number
    return 0


def _render_step(state: Any, step_number: int) -> str:
    """Render the routed step for the decision prompt.

    Renders the fields the plan schema carries and the node's user prompt
    promises: the step number, its summary and its success criteria.

    :param state: The graph state.
    :param step_number: The routed step number.
    :returns: The rendered step block.
    """
    steps = _field(_field(state, "plan"), "step_list", []) or []
    for step in steps:
        if _field(step, "step_number") != step_number:
            continue
        summary = str(_field(step, "summary", "") or "")
        criteria = str(_field(step, "success_criteria", "") or "")
        lines = [f"Step {step_number}: {summary}".strip()]
        if criteria:
            lines.append(f"Success criteria: {criteria}")
        return "\n".join(lines)
    return f"Step {step_number}"


def _render_domains(retriever_config: RetrieverConfig | None) -> str:
    """Render the configured catalogue domains for the decision prompt.

    :param retriever_config: The retriever configuration, if any.
    :returns: One bullet per domain, or a no-catalogue note.
    """
    if retriever_config is None or not retriever_config.domains:
        return "(no catalogue domains configured)"
    lines: list[str] = []
    for name, domain in retriever_config.domains.items():
        description = _field(domain, "description", "") or ""
        line = f"- {name}"
        if description:
            line = f"{line}: {description}"
        lines.append(line)
    return "\n".join(lines)


def _headings_of(doc: Any) -> list[str]:
    """Return a document's headings metadata as a list of strings.

    :param doc: A LangChain-style document.
    :returns: The ``headings`` metadata, outermost first.
    """
    headings = _field(_field(doc, "metadata", {}), "headings", []) or []
    if isinstance(headings, (list, tuple)):
        return [str(item) for item in headings]
    return []


def _default_lookup(
    *,
    query: str,
    domain: str,
    stores: VSRetriever | None = None,
    bm25_stores: BM25RetrieverManager | None = None,
) -> list[dict[str, Any]]:
    """Deterministic vector and keyword lookup, fused with RRF.

    Mirrors the retrieval behind
    :func:`klea_utils.mcp.tool_impls.stores.search_stores`: every configured
    backend for *domain* is queried, and when both a vector and a BM25 backend
    are present their result sets are fused with
    :func:`klea_utils.stores.utils.rrf_merge`.

    :param query: The lookup query.
    :param domain: The catalogue domain to search.
    :param stores: Vector-store retriever manager, when configured.
    :param bm25_stores: BM25 retriever manager, when configured.
    :returns: One ``{"file_name", "headings"}`` dict per hit, in fused order.
    """
    result_sets: list[tuple[str, list[tuple[Any, float]]]] = []
    for manager in (stores, bm25_stores):
        if manager is None:
            continue
        try:
            hits = manager.retrieve(domain, query)
        # A single backend fault must not fail the lookup; the fused result
        # simply carries fewer sources (the same best-effort stance as the
        # store-search tool).
        except Exception:
            logger.debug("Evidence backend failed for domain %r", domain, exc_info=True)
            continue
        if hits:
            result_sets.append((manager.source_label, hits))

    if not result_sets:
        return []
    if len(result_sets) == 1:
        merged = list(result_sets[0][1])
    else:
        merged = rrf_merge(result_sets)
    return [
        {
            "file_name": str(_field(_field(doc, "metadata", {}), "file_name", "")),
            "headings": _headings_of(doc),
        }
        for doc, _score in merged
    ]


def _append_evidence(
    state: Any, step_number: int, record: StepEvidence
) -> dict[int, list[StepEvidence]]:
    """Append one evidence record to a copy of the per-step evidence map.

    :param state: The graph state.
    :param step_number: The routed step number.
    :param record: The record to append.
    :returns: A new ``{step_number: [StepEvidence, ...]}`` mapping.
    """
    current = dict(_field(state, "evidence", {}) or {})
    current[step_number] = list(current.get(step_number, [])) + [record]
    return current


def _blocked_plan_update(state: Any, step_number: int) -> dict[str, Any]:
    """Return the plan update that raises the cannot-ground ask.

    ADR-0065 raises the ask in code, not by the model: once a step's evidence
    lookup has spent the :data:`MAX_RETRIEVALS` cap without a candidate, the
    step is blocked with its question (``StepSchema.needs_input``) and the plan
    becomes ``needs_input``, so the run pauses at the input HITL.

    The ask fires once: the blocked step is no longer ``pending``, and the node
    only ever resolves the first ``pending`` step, so a later invocation cannot
    select it again.

    :param state: The graph state.
    :param step_number: The step the failed lookup belongs to.
    :returns: ``{"plan": <plan>}`` carrying the blocked step and the
        ``needs_input`` status, or ``{}`` when no ask is due (no plan, an
        unknown step, or a step that is no longer ``pending``).
    """
    # Imported here: ``VerifyingClaims`` imports this module's
    # ``MAX_RETRIEVALS``, so a module-level import would be circular.
    from klea_agent.nodes.verifying_claims import CANNOT_GROUND_QUESTION

    plan = _field(state, "plan", None)
    if plan is None:
        return {}
    steps = list(_field(plan, "step_list", []) or [])
    for index, step in enumerate(steps):
        if _field(step, "step_number") != step_number:
            continue
        status = str(_field(step, "status", "") or "").strip().lower()
        if status != "pending":
            return {}
        blocked = {"status": "failed", "needs_input": [CANNOT_GROUND_QUESTION]}
        if isinstance(step, dict):
            steps[index] = {**step, **blocked}
        else:
            steps[index] = step.model_copy(update=blocked)
        break
    else:
        return {}
    if isinstance(plan, dict):
        new_plan: Any = {**plan, "step_list": steps, "status": "needs_input"}
    else:
        new_plan = plan.model_copy(update={"step_list": steps, "status": "needs_input"})
    return {"plan": new_plan}


class RetrievingEvidence(BaseLLMNode[KleaAgentState, BaseModel]):
    """Decide and retrieve one step's supporting evidence.

    An LLM-backed node making a single constrained decision call (constrained
    by the base node's ``output_schema``) that returns whether evidence is
    required, the catalogue domain (an ``enum.Enum`` over the configured
    domains, never free text) and the query.  It then runs one deterministic lookup
    through the injected retriever callable, RRF-fusing a vector and a BM25
    backend with :func:`klea_utils.stores.utils.rrf_merge` when both are
    configured.

    The node is not registered in the graph yet (Phase 3).  It writes the
    per-step evidence, the chosen domain, the query and the attempt/failure
    marker, plus the deterministic cannot-ground ``needs_input`` ask once the
    re-retrieval cap is spent, and never a per-claim verification outcome.
    """

    prompt_prefix = "RetrievingEvidence"
    model_role = "chat"
    # Deterministic evidence decisions: no sampling creativity.
    model_defaults: ClassVar[dict[str, Any]] = {"temperature": 0.0}

    def __init__(
        self,
        *,
        logger: logging.Logger,
        label: str = "Retrieving evidence",
        retriever_config: RetrieverConfig | None = None,
        stores: VSRetriever | None = None,
        bm25_stores: BM25RetrieverManager | None = None,
        lookup: LookupFn | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialise the node.

        :param logger: Node logger.
        :param label: Display label for the node.
        :param retriever_config: Catalogue configuration used to constrain the
            domain choice and render the prompt.
        :param stores: Vector-store retriever manager, when configured.
        :param bm25_stores: BM25 retriever manager, when configured.
        :param lookup: Deterministic lookup callable injected for tests; when
            omitted the node uses its own RRF-fused retriever lookup.
        """
        decision_model = _build_decision_model(_catalogue_domains(retriever_config))
        super().__init__(
            logger=logger,
            label=label,
            output_schema=decision_model,
            **kwargs,
        )
        self.retriever_config = retriever_config
        self._stores = stores
        self._bm25_stores = bm25_stores
        self._lookup: LookupFn = lookup or self._default_lookup
        self._decision_model = decision_model

    def _get_output_schema(self, state: Any, ctx: Any) -> type[BaseModel]:
        """Return the per-run decision schema for the constrained call.

        The base node resolves the schema for each call through this hook, so
        the catalogue domain type is rebuilt from the configured domains and
        can never degrade to a free-text domain.

        :param state: The graph state; unused, the schema is per-instance.
        :param ctx: Per-run node context; unused, the schema is per-instance.
        :returns: The instance's constrained evidence-decision model.
        """
        model = getattr(self, "_decision_model", None)
        if model is None:
            model = _build_decision_model(
                _catalogue_domains(getattr(self, "retriever_config", None))
            )
            self._decision_model = model
        return model

    def _default_lookup(self, *, query: str, domain: str) -> list[dict[str, Any]]:
        """Run the deterministic RRF-fused lookup against the backends.

        :param query: The lookup query.
        :param domain: The catalogue domain to search.
        :returns: Hit dicts in fused order.
        """
        return _default_lookup(
            query=query,
            domain=domain,
            stores=self._stores,
            bm25_stores=self._bm25_stores,
        )

    def _get_prompt_variables(self, state: Any, ctx: Any) -> dict:
        """Build the prompt variables for the single decision call.

        :param state: The graph state.
        :param ctx: Per-run node context; accepted to match the base hook and
            unused because the decision prompt reads the state alone.
        :returns: The ``step_block`` and ``domains_block`` prompt variables.
        """
        step_number = _resolve_step_number(state)
        return {
            "step_block": _render_step(state, step_number),
            "domains_block": _render_domains(self.retriever_config),
        }

    def _get_default_error_result(self, ctx: Any) -> BaseModel:
        """Return the no-evidence decision when the model produced no output.

        Failing closed here means a model failure can never be mistaken for
        retrieved evidence: the decision says no evidence is required and
        carries an empty query, so :meth:`retrieve` writes no state key at
        all.

        :param ctx: Per-run node context; accepted to match the base hook and
            unused because no state is read or written here.
        :returns: The node's own decision schema with no evidence required.
        """
        self.logger.error(
            "RetrievingEvidence._get_default_error_result: evidence decision "
            "failed; returning the no-evidence decision"
        )
        schema: Any = self._get_output_schema(None, ctx)
        return schema(evidence_required=False, query="")

    def retrieve(self, state: Any, decision: Any) -> dict[str, Any]:
        """Apply one decision and return the per-step evidence update.

        Enforces the cap of :data:`MAX_RETRIEVALS` re-retrievals per step: an
        exhausted step is recorded as an evidence failure with the count
        advanced and never as a pass.

        :param state: The graph state.
        :param decision: The parsed evidence decision.
        :returns: The state update writing evidence, domain and attempts, plus
            the cannot-ground plan ask when the cap is spent.
        """
        step_number = _resolve_step_number(state)
        required = bool(_field(decision, "evidence_required", False))
        chosen_domain = _field(decision, "domain", "") or ""
        # Flatten an enum member to the plain string the state records.
        domain = str(getattr(chosen_domain, "value", chosen_domain))
        query = str(_field(decision, "query", "") or "")

        if not required:
            return {}

        attempts = dict(_field(state, "evidence_attempts", {}) or {})
        used = int(attempts.get(step_number, 0))

        if used >= MAX_RETRIEVALS:
            return self._record_failure(state, step_number, used, query, domain)

        hits: list[dict[str, Any]] = []
        try:
            hits = self._lookup(query=query, domain=domain)
        except Exception:
            logger.debug(
                "Evidence lookup failed for step %s", step_number, exc_info=True
            )
            hits = []

        if not hits:
            return self._record_failure(state, step_number, used + 1, query, domain)

        return self._record_success(state, step_number, query, domain, hits)

    def _record_success(
        self,
        state: Any,
        step_number: int,
        query: str,
        domain: str,
        hits: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Record a successful lookup (the first hit's locator).

        :param state: The graph state.
        :param step_number: The routed step number.
        :param query: The lookup query.
        :param domain: The chosen catalogue domain.
        :param hits: The lookup hits, best first.
        :returns: The state update.
        """
        top = hits[0] if hits else {}
        record = StepEvidence(
            query=query,
            domain=domain,
            file_name=str(_field(top, "file_name", "") or ""),
            headings=[str(item) for item in (_field(top, "headings", []) or [])],
            failed=False,
        )
        return {
            "evidence": _append_evidence(state, step_number, record),
            "evidence_domain": {
                **dict(_field(state, "evidence_domain", {}) or {}),
                step_number: domain,
            },
        }

    def _record_failure(
        self,
        state: Any,
        step_number: int,
        attempts_used: int,
        query: str,
        domain: str,
    ) -> dict[str, Any]:
        """Record an evidence failure with the re-retrieval count advanced.

        Once the re-retrieval cap is spent the deterministic cannot-ground ask
        is raised in code (ADR-0065): the blocked step carries its question and
        the plan becomes ``needs_input``, so the run pauses for the user.

        :param state: The graph state.
        :param step_number: The routed step number.
        :param attempts_used: The advanced attempt count for the step.
        :param query: The lookup query.
        :param domain: The chosen catalogue domain.
        :returns: The state update (evidence, domain, attempts, and the plan
            ask at the cap).
        """
        record = StepEvidence(query=query, domain=domain, failed=True)
        update: dict[str, Any] = {
            "evidence": _append_evidence(state, step_number, record),
            "evidence_domain": {
                **dict(_field(state, "evidence_domain", {}) or {}),
                step_number: domain,
            },
            "evidence_attempts": {
                **dict(_field(state, "evidence_attempts", {}) or {}),
                step_number: attempts_used,
            },
        }
        if attempts_used >= MAX_RETRIEVALS:
            # The cap is spent: raise the deterministic cannot-ground ask in
            # code (ADR-0065), blocking the step and setting the plan to
            # ``needs_input`` for the input HITL.  Below the cap the counted
            # failure stands alone and the next routing pass may retry.
            update.update(_blocked_plan_update(state, step_number))
        return update

    def _update_state(
        self,
        result: Any,
        state: Any,
        ctx: Any = None,
    ) -> dict[str, Any]:
        """Translate the single decision call into the state update.

        :param result: The parsed evidence decision from the base node.
        :param state: The graph state.
        :param ctx: The base node's per-call context, unused here.
        :returns: The retriever's state update, or ``{}`` when no decision was
            supplied.
        """
        if result is None:
            return {}
        return self.retrieve(state, result)
