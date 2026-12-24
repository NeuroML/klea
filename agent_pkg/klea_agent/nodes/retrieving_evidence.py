#!/usr/bin/env python3
"""
``Retrieving evidence`` node for scientific mode (ADR-0065).

This module implements the ``Retrieving evidence`` node of
``devdocs/system/scientific-mode-plan.md``.  For each executable plan step of
the round it is routed for, the node decides in one place whether evidence is
required, which configured stores-catalogue domain the lookup is confined to,
and the query.  It then performs a deterministic, RRF-fused lookup per
evidence-requiring step and records the outcome as per-step evidence.

The node is registered once in ``agent_pkg/klea_agent/klea_agent.py``
(``self._retrieving_evidence_node``) and reached both as a deterministic
pre-plan coverage call right after ``Resetting state`` (no LLM, no lookup: it
returns the bounded ``corpus_coverage`` block built from the stores catalogue)
and through the scientific-mode gates on the planner, review and evaluation
edges; on the gate entries it runs before the execution entry, so the round's
steps are still ``pending``.  It
writes one merged per-step
evidence record (the ``required`` flag, the catalogue ``domain``, the bounded
``attempts`` count and the nested per-attempt evidence list), and -- once the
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
import re
import unicodedata
from collections.abc import Callable
from enum import Enum
from typing import TYPE_CHECKING, Any, ClassVar, override

from klea_utils.mcp.tool_impls.stores import render_catalogue
from klea_utils.nodes.base import BaseLLMNode
from klea_utils.nodes.tools_picker import MAX_BATCH_STEPS
from klea_utils.stores.config import RetrieverConfig
from klea_utils.stores.utils import rrf_merge
from pydantic import BaseModel, Field, create_model

from ..schemas import KleaAgentState, StepEvidence, StepEvidenceHit, StepEvidenceRecord

if TYPE_CHECKING:
    from klea_utils.stores.retrieval.bm25 import BM25RetrieverManager
    from klea_utils.stores.retrieval.vs import VSRetriever


logger = logging.getLogger(__name__)

__all__ = [
    "CORPUS_COVERAGE_DOMAIN_MAX_CHARS",
    "CORPUS_COVERAGE_TOTAL_MAX_CHARS",
    "CORPUS_COVERAGE_UNKNOWN",
    "EVIDENCE_HIT_TEXT_MAX_CHARS",
    "MAX_EVIDENCE_HITS",
    "MAX_RETRIEVALS",
    "RetrievingEvidence",
    "build_corpus_coverage",
]

#: Maximum re-retrievals allowed per plan step before a step is recorded as an
#: evidence failure.  The node advances the record's ``attempts`` on every
#: failed lookup and never records a pass once this cap is reached (ADR-0065).
MAX_RETRIEVALS = 2

#: Maximum retrieved hits stored per ``StepEvidence`` attempt.
MAX_EVIDENCE_HITS = 3

#: Maximum characters of one hit's normalized text included in prompts,
#: including the `` [truncated]`` marker.
EVIDENCE_HIT_TEXT_MAX_CHARS = 600

#: Maximum characters rendered for one catalogue domain in the pre-plan corpus
#: coverage block.
CORPUS_COVERAGE_DOMAIN_MAX_CHARS = 1000

#: Maximum characters rendered for the whole pre-plan corpus coverage block
#: (before the short truncation notes).
CORPUS_COVERAGE_TOTAL_MAX_CHARS = 4000

#: Fail-closed corpus coverage text used when no readable stores catalogue is
#: configured.
CORPUS_COVERAGE_UNKNOWN = (
    "Corpus coverage unknown: no readable stores catalogue is configured. "
    "Treat corpus contents as unknown and do not assume any collection is "
    "available."
)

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


def _bounded_hit_text(raw: Any) -> str:
    """Normalize and bound one retrieved hit's passage text.

    The text is Unicode NFKC-normalized, every run of whitespace or control
    characters is collapsed to one ASCII space, surrounding whitespace is
    stripped, and text longer than ``EVIDENCE_HIT_TEXT_MAX_CHARS`` is clipped
    so the body plus its `` [truncated]`` marker fits the cap.

    :param raw: The retrieved passage text, or any value coercible to text.
    :returns: The normalized, bounded text.
    """
    normalized = unicodedata.normalize("NFKC", str(raw or ""))
    normalized = re.sub(r"[\s\x00-\x1f\x7f]+", " ", normalized).strip()
    if len(normalized) <= EVIDENCE_HIT_TEXT_MAX_CHARS:
        return normalized
    marker = " [truncated]"
    body_limit = EVIDENCE_HIT_TEXT_MAX_CHARS - len(marker)
    return f"{normalized[:body_limit].rstrip()}{marker}"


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

    One call decides the whole round, so the schema is a flat list of per-step
    decisions rather than a single decision: a dynamic-key object is closed to
    ``{}`` by strict structured-output modes, so code groups the list by
    ``step_number`` instead, mirroring the evaluator's per-step verdict list.

    Each decision's ``domain`` field is an ``enum.Enum`` over the configured
    catalogue domain keys, so the model can only ever choose one of the real
    domains and never free text.  When no catalogue is configured the field
    degrades to ``str``, because an enum with no members is not constructible.

    :param domains: The configured stores-catalogue domain names.
    :returns: A pydantic model class for the constrained round decision.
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
    step_decision = create_model(
        "EvidenceStepDecision",
        # The plan step this decision is for; positive.
        step_number=(int, Field(default=0)),
        # True when the step needs supporting evidence.
        evidence_required=(bool, Field(default=False)),
        # One short sentence on why the step does or does not need documents.
        reason=(str, Field(default="")),
        # The configured catalogue domain this step's lookup is confined to.
        domain=(domain_type, Field(default=default_domain)),
        # The lookup query for this step.
        query=(str, Field(default="")),
    )
    # The element class is built at runtime, so the list type can
    # only be a runtime expression; the field still validates each element.
    decisions_type: Any = list[step_decision]  # ty: ignore[invalid-type-form]
    return create_model(
        "EvidenceDecisions",
        # One decision per listed plan step; code groups them by step_number.
        decisions=(decisions_type, Field(default_factory=list)),
    )


def _selected_steps(state: Any) -> list[Any]:
    """Return the plan steps this invocation decides: one homogeneous round.

    The node decides every step a batch dispatches in one round, so it uses the
    same batch key as the binder and the evaluator: ``PlanSchema.next_batch``
    capped at ``MAX_BATCH_STEPS``.  The steps are still ``pending`` when this
    node runs, because it is reached before the execution entry.

    :param state: The graph state.
    :returns: The round's steps, in step order; ``[]`` when the plan is absent
        or carries no batch.
    """
    plan = _field(state, "plan", None)
    if plan is None or not hasattr(plan, "next_batch"):
        return []
    return list(plan.next_batch(MAX_BATCH_STEPS))


def _is_preplan_call(state: Any) -> bool:
    """Return True when this invocation runs before a plan is dispatched.

    ``Retrieving evidence`` serves two entries: the deterministic pre-plan
    coverage call right after ``Resetting state`` (no runnable step) and the
    scientific-mode gate entries, which always carry a runnable batch.  The
    predicate reuses :func:`_selected_steps` so a batch of selected steps
    always takes the unchanged in-round decision path.

    :param state: The graph state.
    :returns: True when there is no selected batch to decide.
    """
    return not _selected_steps(state)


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


def _coverage_domain_block(entry: dict[str, Any]) -> str:
    """Render one catalogue domain entry for the corpus coverage block.

    :param entry: One :func:`render_catalogue` entry.
    :returns: The rendered domain block, capped at
        :data:`CORPUS_COVERAGE_DOMAIN_MAX_CHARS` characters and flagged when
        it was truncated.
    """
    name = str(_field(entry, "domain", "") or "")
    description = str(_field(entry, "description", "") or "").strip() or "(none)"
    vector_names = [str(item) for item in (_field(entry, "vector_stores", []) or [])]
    bm25_names = [str(item) for item in (_field(entry, "bm25_stores", []) or [])]
    filters: list[str] = []
    for field in _field(entry, "filter_fields", []) or []:
        field_name = str(_field(field, "name", "") or "")
        value_type = str(_field(field, "value_type", "") or "")
        if field_name:
            filters.append(f"{field_name} ({value_type})")
        elif value_type:
            filters.append(value_type)
    block = "\n".join(
        [
            f"### {name}".strip(),
            f"Description: {description}",
            "Vector stores: " + (", ".join(vector_names) or "(none)"),
            "BM25 stores: " + (", ".join(bm25_names) or "(none)"),
            "Filter fields: " + (", ".join(filters) or "(none)"),
        ]
    )
    if len(block) <= CORPUS_COVERAGE_DOMAIN_MAX_CHARS:
        return block
    return (
        f"{block[:CORPUS_COVERAGE_DOMAIN_MAX_CHARS].rstrip()}\n"
        "[truncated: domain entry capped at "
        f"{CORPUS_COVERAGE_DOMAIN_MAX_CHARS} characters]"
    )


def build_corpus_coverage(retriever_config: RetrieverConfig | None) -> str:
    """Render a bounded, deterministic summary of the configured corpus.

    Built only from the stores catalogue (``RetrieverConfig.domains``) via
    :func:`klea_utils.mcp.tool_impls.stores.render_catalogue`, so it costs a
    handful of string operations: no manifest, metadata map or store backend
    is read.  The result is the Planner's pre-plan statement of what the
    configured collections hold, and it fails closed to
    :data:`CORPUS_COVERAGE_UNKNOWN` when no readable catalogue is configured.

    :param retriever_config: The retriever configuration, if any.
    :returns: The rendered coverage block, or the fail-closed unknown text.
    """
    try:
        if retriever_config is None or not retriever_config.domains:
            logger.warning("no stores catalogue configured for corpus coverage")
            return CORPUS_COVERAGE_UNKNOWN
        entries = render_catalogue(retriever_config)
        blocks = [_coverage_domain_block(entry) for entry in entries]
    except Exception:
        logger.warning(
            "corpus coverage could not be rendered; failing closed",
            exc_info=True,
        )
        return CORPUS_COVERAGE_UNKNOWN
    if not blocks:
        logger.warning("stores catalogue rendered no domain for corpus coverage")
        return CORPUS_COVERAGE_UNKNOWN

    kept: list[str] = []
    used = 0
    omitted = 0
    for block in blocks:
        separator = 2 if kept else 0
        if used + separator + len(block) > CORPUS_COVERAGE_TOTAL_MAX_CHARS:
            omitted += 1
            continue
        kept.append(block)
        used += separator + len(block)
    if not kept:
        logger.warning("no catalogue domain fit the corpus coverage budget")
        return CORPUS_COVERAGE_UNKNOWN

    rendered = "\n\n".join(kept)
    if omitted:
        rendered = (
            f"{rendered}\n"
            f"[truncated: {omitted} domain(s) omitted "
            f"({CORPUS_COVERAGE_TOTAL_MAX_CHARS} character budget)]"
        )
    return rendered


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
    :returns: Up to ``MAX_EVIDENCE_HITS`` ``{"file_name", "headings", "text"}``
        dicts in fused order.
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
            logger.debug(f"Evidence backend failed: {domain = }", exc_info=True)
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
            "text": _bounded_hit_text(_field(doc, "page_content", "") or ""),
        }
        for doc, _score in merged[:MAX_EVIDENCE_HITS]
    ]


def _merged_record(
    state: Any,
    step_number: int,
    *,
    required: bool,
    domain: str = "",
    attempts: int | None = None,
    record: StepEvidence | None = None,
    reason: str = "",
) -> dict[int, StepEvidenceRecord]:
    """Return the per-step map with one step's merged record updated.

    The single ``step_evidence`` key carries one :class:`StepEvidenceRecord`
    per plan step.  This helper folds one write into that record: it keeps the
    step's earlier ``reason`` unless this write supplies one, appends *record*
    to the nested per-attempt list when one is given, and advances
    ``attempts`` only when a count is supplied (a successful lookup keeps the
    previous count).

    :param state: The graph state.
    :param step_number: The routed step number.
    :param required: Whether the step needs supporting documents.
    :param domain: The catalogue domain, when this write names one.
    :param attempts: The advanced attempt count, or ``None`` to keep it.
    :param record: The per-attempt record to append, when this write made one.
    :param reason: The step's requirement reason, when this write names one; a
        blank value keeps the earlier one.
    :returns: A new ``{step_number: StepEvidenceRecord}`` mapping.
    """
    current = dict(_field(state, "step_evidence", {}) or {})
    previous = current.get(step_number)
    per_attempt = list(_field(previous, "evidence", []) or []) if previous else []
    if record is not None:
        per_attempt.append(record)
    if attempts is None:
        attempts = int(_field(previous, "attempts", 0) or 0) if previous else 0
    previous_reason = str(_field(previous, "reason", "") or "") if previous else ""
    current[step_number] = StepEvidenceRecord(
        required=required,
        reason=reason or previous_reason,
        domain=domain or str(_field(previous, "domain", "") or ""),
        attempts=int(attempts),
        evidence=per_attempt,
    )
    return current


def _requirement_disputes(state: Any, step_numbers: set[int]) -> dict[int, str]:
    """Return the first non-empty requirement-dispute reason per step.

    The verifier writes the flag per claim record but the retriever reads it
    per step, so several flagged records for one step fold into one reason.

    :param state: The graph state.
    :param step_numbers: The step numbers to read.
    :returns: ``{step_number: reason}`` for the disputed steps only.
    """
    records_by_step = dict(_field(state, "claim_verification", {}) or {})
    disputes: dict[int, str] = {}
    for step_number in step_numbers:
        for record in records_by_step.get(step_number) or []:
            reason = str(_field(record, "requirement_dispute", "") or "")
            if reason:
                disputes[step_number] = reason
                break
    return disputes


def _recorded_required(state: Any, step_number: int) -> bool:
    """Return a step's recorded document requirement.

    :param state: The graph state.
    :param step_number: The plan step number.
    :returns: The merged record's ``required`` flag; a step with no record is
        read as required (fail-closed).
    """
    records = dict(_field(state, "step_evidence", {}) or {})
    return bool(_field(records.get(step_number), "required", True))


def _step_summary(state: Any, step_number: int) -> str:
    """Return a step's summary, or a plain label when it has none.

    :param state: The graph state.
    :param step_number: The plan step number.
    :returns: The step's summary text, falling back to ``Step N``.
    """
    steps = _field(_field(state, "plan"), "step_list", []) or []
    for step in steps:
        if int(_field(step, "step_number", 0) or 0) != step_number:
            continue
        return str(_field(step, "summary", "") or "") or f"Step {step_number}"
    return f"Step {step_number}"


def _cleared_disputes(state: Any, step_numbers: set[int]) -> dict[int, list[Any]]:
    """Blank the consumed requirement-dispute flags on the stored records.

    Only the records named by *step_numbers* that carry a non-empty flag are
    rewritten, and only that field is blanked: no verdict, quote, reason or
    origin is touched.

    :param state: The graph state.
    :param step_numbers: The steps whose flag was consumed this round.
    :returns: The whole ``claim_verification`` map with the consumed records
        rewritten, or ``{}`` when no flag was consumed.
    """
    records_by_step = dict(_field(state, "claim_verification", {}) or {})
    if not records_by_step or not step_numbers:
        return {}
    cleared: dict[int, list[Any]] = {}
    for step_number in step_numbers:
        rewritten: list[Any] = []
        changed = False
        for record in records_by_step.get(step_number) or []:
            if not str(_field(record, "requirement_dispute", "") or ""):
                rewritten.append(record)
                continue
            if isinstance(record, dict):
                rewritten.append({**record, "requirement_dispute": ""})
            else:
                rewritten.append(record.model_copy(update={"requirement_dispute": ""}))
            changed = True
        if changed:
            cleared[step_number] = rewritten
    if not cleared:
        return {}
    return {**records_by_step, **cleared}


def _merge_update(update: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Merge one step's state update into the round's accumulated update.

    The per-key map (``step_evidence``) is merged entry by entry; every other
    key is replaced.  Each step's map is
    a full snapshot of the state plus that step's own write, so for a step an
    earlier decision of this round already wrote, the entry accumulated here is
    the fresher one: keeping it means a later step's snapshot cannot drop an
    earlier step's appended record or regress its advanced attempt count.

    :param update: The accumulated round update, modified in place.
    :param extra: One step's update to fold in.
    :returns: The same accumulated update.
    """
    for key, value in extra.items():
        current = update.get(key)
        if isinstance(value, dict) and isinstance(current, dict):
            update[key] = {**value, **current}
        else:
            update[key] = value
    return update


def _blocked_plan_update(state: Any, step_numbers: list[int]) -> dict[str, Any]:
    """Return the plan update that raises the cannot-ground ask.

    ADR-0065 raises the ask in code, not by the model: once a step's evidence
    lookup has spent the :data:`MAX_RETRIEVALS` cap without a candidate, the
    step is blocked with its question (``StepSchema.needs_input``) and the plan
    becomes ``needs_input``, so the run pauses at the input HITL.

    The ask fires once per step: a blocked step is no longer ``pending``, so it
    is not part of a later round's batch and cannot be selected again.  Every
    step of the round that spent the cap is blocked in this one plan update.

    :param state: The graph state.
    :param step_numbers: The steps whose lookup spent the cap in this round.
    :returns: ``{"plan": <plan>}`` carrying the blocked steps and the
        ``needs_input`` status, or ``{}`` when no ask is due (no plan, unknown
        steps, or steps that are no longer ``pending``).
    """
    # Imported here: ``VerifyingClaims`` imports this module's
    # ``MAX_RETRIEVALS``, so a module-level import would be circular.
    from klea_agent.nodes.verifying_claims import CANNOT_GROUND_QUESTION

    plan = _field(state, "plan", None)
    if plan is None or not step_numbers:
        return {}
    wanted = set(step_numbers)
    steps = list(_field(plan, "step_list", []) or [])
    blocked: list[int] = []
    for index, step in enumerate(steps):
        number = _field(step, "step_number")
        if number not in wanted:
            continue
        status = str(_field(step, "status", "") or "").strip().lower()
        if status != "pending":
            continue
        changes = {"status": "failed", "needs_input": [CANNOT_GROUND_QUESTION]}
        if isinstance(step, dict):
            steps[index] = {**step, **changes}
        else:
            steps[index] = step.model_copy(update=changes)
        blocked.append(int(number))
    if not blocked:
        return {}
    if isinstance(plan, dict):
        new_plan: Any = {**plan, "step_list": steps, "status": "needs_input"}
    else:
        new_plan = plan.model_copy(update={"step_list": steps, "status": "needs_input"})
    return {"plan": new_plan}


#: Maximum length of one hit excerpt rendered in the evidence notice and the
#: inspection pane.  Below ``EVIDENCE_HIT_TEXT_MAX_CHARS`` (the stored bound)
#: and above the 80-char summary caps, so a reader sees the passage start.
EVIDENCE_EXCERPT_MAX_CHARS = 200


def _evidence_excerpt(text: str) -> str:
    """Return a whitespace-collapsed, bounded excerpt of one passage's text.

    Delegates to :func:`klea_agent.schemas.truncate_plan_goal`, the single
    one-line truncation helper, with ``reserve_ellipsis=False`` so up to
    :data:`EVIDENCE_EXCERPT_MAX_CHARS` characters are kept and the ``...``
    marker is appended on top of them (unchanged output).  Kept as a thin
    name because the notice and the inspection pane both call it.

    :param text: The stored passage text of one evidence hit.
    :returns: The collapsed text, truncated to
        :data:`EVIDENCE_EXCERPT_MAX_CHARS` with an ellipsis when longer.
    """
    from klea_agent.schemas import truncate_plan_goal

    return truncate_plan_goal(
        str(text or ""),
        max_chars=EVIDENCE_EXCERPT_MAX_CHARS,
        reserve_ellipsis=False,
    )


def _evidence_excerpt_lines(found: Any) -> list[str]:
    """Return the indented excerpt lines for the retrieved attempt *found*.

    One line per stored hit (the hits are already bounded by
    :data:`MAX_EVIDENCE_HITS`), each ``  - <file>: <excerpt>`` with the file
    prefix dropped when the hit carries no file name.  A hit with no passage
    text is skipped.

    :param found: The step's successful ``StepEvidence`` attempt.
    :returns: The excerpt lines, or an empty list when no hit carries text.
    """
    lines: list[str] = []
    for hit in list(_field(found, "hits", []) or [])[:MAX_EVIDENCE_HITS]:
        excerpt = _evidence_excerpt(str(_field(hit, "text", "") or ""))
        if not excerpt:
            continue
        hit_file = str(_field(hit, "file_name", "") or "")
        prefix = f"{hit_file}: " if hit_file else ""
        lines.append(f"  - {prefix}{excerpt}")
    return lines


def _evidence_notice_lines(state: Any, update: dict[str, Any]) -> list[str]:
    """Return the per-step notice lines for one evidence round.

    One line per selected step in step order: a missing decision, an exempt
    step, a retrieved source, a failed lookup below the cap, or a step
    blocked at the cap.  A retrieved step is followed by one indented line per
    stored hit carrying a truncated excerpt of its passage text.

    :param state: The graph state holding the plan.
    :param update: The state update :meth:`RetrievingEvidence.retrieve`
        returned.
    :returns: The notice lines, or an empty list when there is nothing to
        report.
    """
    records = dict(update.get("step_evidence", {}) or {})
    lines: list[str] = []
    for step in _selected_steps(state):
        number = int(_field(step, "step_number", 0) or 0)
        record = records.get(number)
        if record is None:
            lines.append(f"Step {number}: no evidence decision returned")
            continue
        if not bool(_field(record, "required", True)):
            lines.append(f"Step {number}: evidence not required")
            continue
        entries = list(_field(record, "evidence", []) or [])
        attempts = int(_field(record, "attempts", 0) or 0)
        found = next(
            (
                entry
                for entry in reversed(entries)
                if not bool(_field(entry, "failed", False))
            ),
            None,
        )
        if found is not None:
            file_name = str(_field(found, "file_name", "") or "")
            domain = str(
                _field(found, "domain", "") or _field(record, "domain", "") or ""
            )
            location = f"{file_name} from {domain}".strip()
            lines.append(f"Step {number}: retrieved {location}".strip())
            lines.extend(_evidence_excerpt_lines(found))
        elif attempts >= MAX_RETRIEVALS:
            lines.append(f"Step {number}: blocked after {attempts} attempts")
        else:
            lines.append(
                f"Step {number}: no evidence found "
                f"(attempt {attempts}/{MAX_RETRIEVALS})"
            )
    return lines


class RetrievingEvidence(BaseLLMNode[KleaAgentState, BaseModel]):
    """Decide and retrieve the round's supporting evidence.

    An LLM-backed node making one constrained decision call per round
    (constrained by the base node's ``output_schema``) that returns one
    decision per listed plan step: whether that step needs evidence, its
    catalogue domain (an ``enum.Enum`` over the configured domains, never free
    text) and its query.  It then runs a deterministic lookup per
    evidence-requiring step through the injected retriever callable,
    RRF-fusing a vector and a BM25 backend with
    :func:`klea_utils.stores.utils.rrf_merge` when both are configured.

    The node is registered once in ``agent_pkg/klea_agent/klea_agent.py``.  It
    serves two entries: a deterministic pre-plan call right after ``Resetting
    state`` (no LLM, no lookup) returning the bounded ``corpus_coverage`` block
    built from the stores catalogue, and the scientific-mode gate entries on
    the planner, review and evaluation edges, where it runs before the
    execution entry, so the round's steps are still ``pending``.  On a gate
    entry it writes the merged per-step record (the ``required`` flag, the
    domain, the attempt count and the nested attempt list), plus the
    deterministic cannot-ground ``needs_input`` ask once the re-retrieval cap
    is spent, and never a per-claim verification outcome.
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

        The schema is configuration: it is built once in ``__init__`` from the
        configured catalogue domains, so this hook only reads it and never
        mutates instance state (ADR-0045).

        :param state: The graph state; unused, the schema is per-instance.
        :param ctx: Per-run node context; unused, the schema is per-instance.
        :returns: The instance's constrained evidence-decision model.
        """
        return self._decision_model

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
        """Build the prompt variables for the round's single decision call.

        Renders every step of the round into ``step_block``, so one call decides
        the whole batch, and keeps ``domains_block`` as the catalogue the
        constrained ``domain`` may name.

        :param state: The graph state.
        :param ctx: Per-run node context; accepted to match the base hook and
            unused because the decision prompt reads the state alone.
        :returns: The ``step_block`` and ``domains_block`` prompt variables.
        """
        step_blocks = [
            _render_step(state, int(_field(step, "step_number", 0) or 0))
            for step in _selected_steps(state)
        ]
        return {
            "step_block": "\n\n".join(step_blocks) or "(no runnable step)",
            "domains_block": _render_domains(self.retriever_config),
        }

    def _get_default_error_result(self, ctx: Any) -> BaseModel:
        """Return the empty round decision when the model produced no output.

        Failing closed here means a model failure can never be mistaken for
        retrieved evidence: the decision list is empty, so :meth:`retrieve`
        writes no state key at all.

        :param ctx: Per-run node context; accepted to match the base hook and
            unused because no state is read or written here.
        :returns: The node's own decision schema with no decisions.
        """
        self.logger.error(
            "evidence decision failed; returning the no-evidence decision"
        )
        schema: Any = self._get_output_schema(None, ctx)
        return schema(decisions=[])

    def _inspect_payload(
        self, state: Any, decision: Any, update: dict[str, Any], ctx: Any = None
    ) -> Any:
        """Build this round's inspection payload from the fresh state update.

        The records are read from *update* -- the merged per-step
        ``step_evidence`` entries :meth:`retrieve` wrote -- never from the
        stale copies on the round's input state, so the pane shows the
        attempts this round produced.  Blocked steps (the re-retrieval cap
        spent) and missing steps (a selected step the model returned no
        decision for) are derived with the rules :meth:`retrieve` applies.

        :param state: The graph state, read for the round's selected steps.
        :param decision: The parsed round decision.
        :param update: The state update :meth:`retrieve` returned.
        :returns: The ``inspect`` payload, or ``None`` when the round decided
            nothing.
        """
        from klea_utils.llm import (
            extract_llm_output_content,
            prompt_value_to_messages,
        )
        from klea_utils.nodes.abstract import NodeStreamData

        decisions = list(_field(decision, "decisions", []) or [])
        if not decisions:
            return None

        rows: list[dict[str, Any]] = []
        for item in decisions:
            chosen = _field(item, "domain", "") or ""
            rows.append(
                {
                    "step_number": int(_field(item, "step_number", 0) or 0),
                    "evidence_required": bool(_field(item, "evidence_required", False)),
                    "domain": str(getattr(chosen, "value", chosen)),
                    "query": str(_field(item, "query", "") or ""),
                    "reason": str(_field(item, "reason", "") or ""),
                }
            )

        fresh = dict(_field(update, "step_evidence", {}) or {})
        records: dict[str, Any] = {}
        for step_number, record in sorted(fresh.items()):
            records[str(step_number)] = {
                "required": bool(_field(record, "required", True)),
                "domain": str(_field(record, "domain", "") or ""),
                "attempts": int(_field(record, "attempts", 0) or 0),
                "reason": str(_field(record, "reason", "") or ""),
                "evidence": [
                    {
                        "query": str(_field(entry, "query", "") or ""),
                        "domain": str(_field(entry, "domain", "") or ""),
                        "file_name": str(_field(entry, "file_name", "") or ""),
                        "headings": [
                            str(heading)
                            for heading in (_field(entry, "headings", []) or [])
                        ],
                        "failed": bool(_field(entry, "failed", False)),
                        "excerpts": [
                            {
                                "file_name": str(_field(hit, "file_name", "") or ""),
                                "headings": [
                                    str(heading)
                                    for heading in (_field(hit, "headings", []) or [])
                                ],
                                "excerpt": _evidence_excerpt(
                                    str(_field(hit, "text", "") or "")
                                ),
                            }
                            for hit in (_field(entry, "hits", []) or [])
                        ],
                    }
                    for entry in (_field(record, "evidence", []) or [])
                ],
            }

        selected = {
            int(_field(step, "step_number", 0) or 0) for step in _selected_steps(state)
        }
        decided: set[int] = set()
        for row in rows:
            step_number = row["step_number"]
            if step_number <= 0:
                continue
            if selected and step_number not in selected:
                continue
            decided.add(step_number)
        missing = sorted(selected - decided)
        blocked = sorted(
            step_number
            for step_number, record in fresh.items()
            if bool(_field(record, "required", True))
            and int(_field(record, "attempts", 0) or 0) >= MAX_RETRIEVALS
        )

        required_count = sum(1 for row in rows if row["evidence_required"])
        self.logger.debug(
            f"{len(rows) = } {required_count = } {len(blocked) = } {len(missing) = }"
        )
        details: dict[str, Any] = {}
        if ctx is not None:
            prompt = getattr(ctx, "prompt", None)
            if prompt is not None:
                details["input_prompt"] = prompt_value_to_messages(prompt)
            output = getattr(ctx, "output", None)
            if output is not None:
                details["unprocessed_output"] = extract_llm_output_content(output)
        details.update(
            {
                "decisions": rows,
                "step_evidence": records,
                "blocked_steps": blocked,
                "missing_decisions": missing,
            }
        )
        excerpt_items: list[str] = []
        for step_number, record in sorted(fresh.items()):
            entries = list(_field(record, "evidence", []) or [])
            found = next(
                (
                    entry
                    for entry in reversed(entries)
                    if not bool(_field(entry, "failed", False))
                ),
                None,
            )
            if found is None:
                continue
            for line in _evidence_excerpt_lines(found):
                content = line.strip().removeprefix("- ").strip()
                excerpt_items.append(f"Step {step_number}: {content}")
        summary = (
            f"{len(rows)} decision(s); "
            f"{required_count} step(s) require evidence; "
            f"{len(blocked)} blocked"
        )
        if excerpt_items:
            summary = f"{summary}; " + "; ".join(excerpt_items)
        self.logger.debug(f"{len(details) = } {len(excerpt_items) = }")
        return NodeStreamData(
            heading="Evidence Retrieval",
            summary=summary,
            details=details,
        )

    def _get_inspect(self, state: Any, ctx: Any) -> Any:
        """Return this round's inspection-pane entry.

        The payload is built by :meth:`_update_state` from the update the
        round returns and left on the per-run *ctx*: the state seen here is
        the round's input state, so its ``step_evidence`` records are the
        ones carried in, not the ones this round wrote.  The ``step_evidence``
        write stays with :meth:`retrieve` (ADR-0065); this hook only reports
        it (ADR-0013/0040).

        :param state: The graph state (the payload is per-run, from *ctx*).
        :param ctx: Per-run node context carrying the captured payload.
        :returns: The ``inspect`` payload, or ``None`` when the round decided
            nothing.
        """
        payload = getattr(ctx, "inspect_payload", None)
        if payload is None:
            self.logger.debug("no payload captured")
            return None
        details = payload.details or {}
        captured = details.get("decisions") or []
        blocked = details.get("blocked_steps") or []
        missing = details.get("missing_decisions") or []
        self.logger.debug(f"{len(captured) = } {len(blocked) = } {len(missing) = }")
        return payload

    def retrieve(self, state: Any, decision: Any) -> dict[str, Any]:
        """Apply the round's decisions and return the per-step evidence update.

        Each decision is applied for its own ``step_number``: a step that needs
        no evidence writes an exempt record and runs no lookup, and every other
        step runs one deterministic lookup and records it.  The cap of
        :data:`MAX_RETRIEVALS` re-retrievals is enforced per step, so an
        exhausted step is recorded as an evidence failure with the count
        advanced and never as a pass.

        The round's writes are merged into one update, and every step whose
        count reached the cap is blocked together in a single ``needs_input``
        plan ask, so several blocked steps of one round ask once.

        :param state: The graph state.
        :param decision: The parsed round decision (one item per listed step).
        :returns: The state update writing the merged per-step record, plus the
            cannot-ground plan ask when the cap is spent.
        """
        decisions = list(_field(decision, "decisions", []) or [])
        if not decisions:
            return {}

        selected = {
            int(_field(step, "step_number", 0) or 0) for step in _selected_steps(state)
        }
        update: dict[str, Any] = {}
        decided: set[int] = set()
        logger.debug(
            f"entry {len(decisions) = } {len(selected) = } {type(state).__name__ = }"
        )
        blocked: list[int] = []
        disputes = _requirement_disputes(state, selected)
        for item in decisions:
            logger.debug(f"decision {item = }")
            step_number = int(_field(item, "step_number", 0) or 0)
            if step_number <= 0:
                logger.warning("ignoring a decision without a positive step_number")
                continue
            if selected and step_number not in selected:
                logger.warning(
                    "ignoring the decision for step %s, which is outside the round %s",
                    step_number,
                    sorted(selected),
                )
                continue
            decided.add(step_number)
            chosen_domain = _field(item, "domain", "") or ""
            # Flatten an enum member to the plain string the state records.
            domain = str(getattr(chosen_domain, "value", chosen_domain))
            decision_reason = str(_field(item, "reason", "") or "").strip()
            # The verifier may dispute this step's recorded requirement; a flag
            # always flips it, so one rule covers both directions.
            dispute = disputes.get(step_number, "")
            if dispute:
                required = not _recorded_required(state, step_number)
            else:
                required = bool(_field(item, "evidence_required", False))
            # A dispute's own reason explains the flipped requirement, so it
            # wins over the model's decision reason.
            reason = dispute or decision_reason
            if not required:
                # An exempt step runs no lookup and advances no attempt, but it
                # still keeps a record: ``required=False`` is how a reader
                # tells an exemption from an absent record, which reads as
                # required (fail-closed).
                _merge_update(
                    update,
                    {
                        "step_evidence": _merged_record(
                            state,
                            step_number,
                            required=False,
                            domain=domain,
                            reason=reason,
                        )
                    },
                )
                continue

            query = str(_field(item, "query", "") or "")
            if not query:
                # A forced requirement can arrive with no query, because the
                # round decided this step needed no lookup; fall back to the
                # step's own summary so the lookup still runs.
                query = _step_summary(state, step_number)
            records = dict(_field(state, "step_evidence", {}) or {})
            used = int(_field(records.get(step_number), "attempts", 0) or 0)

            if used >= MAX_RETRIEVALS:
                step_update = self._record_failure(
                    state, step_number, used, query, domain, reason=reason
                )
            else:
                hits: list[dict[str, Any]] = []
                try:
                    logger.debug(
                        f"Evidence lookup: {query = } {domain = } {step_number = }"
                    )
                    hits = self._lookup(query=query, domain=domain)
                except Exception:
                    logger.debug(
                        f"Evidence lookup failed for {step_number = }",
                        exc_info=True,
                    )
                    hits = []
                if hits:
                    step_update = self._record_success(
                        state, step_number, query, domain, hits, reason=reason
                    )
                else:
                    step_update = self._record_failure(
                        state, step_number, used + 1, query, domain, reason=reason
                    )
            # The per-step ask is replaced by the round's single combined one.
            if step_update.pop("plan", None) is not None:
                blocked.append(step_number)
            _merge_update(update, step_update)
            # The current step's own write is fresher than the stale copy of
            # its record that an earlier step's state snapshot carried in.
            _owned = (step_update.get("step_evidence") or {}).get(step_number)
            if _owned is not None:
                update.setdefault("step_evidence", {})[step_number] = _owned

        logger.debug(
            f"round result {len(selected) = } "
            f"{len(decided) = } "
            f"{getattr(state, 'evidence_attempts', None) = }"
        )
        missing = sorted(selected - decided)
        if missing:
            logger.warning(
                f"no decision was returned for {missing = }",
            )
        if blocked:
            _merge_update(update, _blocked_plan_update(state, blocked))
        consumed = decided & set(disputes)
        cleared = _cleared_disputes(state, consumed)
        if cleared:
            # Only the consumed flags are blanked; no verdict, quote, reason or
            # origin is touched, so the ask cannot refire on a stale flag.
            update["claim_verification"] = cleared
        return update

    def _record_success(
        self,
        state: Any,
        step_number: int,
        query: str,
        domain: str,
        hits: list[dict[str, Any]],
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        """Record a successful lookup (first-hit locator and bounded hits).

        :param state: The graph state.
        :param step_number: The routed step number.
        :param query: The lookup query.
        :param domain: The chosen catalogue domain.
        :param hits: The lookup hits, best first.
        :param reason: The step's evidence-requirement reason, when one was
            decided.
        :returns: The state update.
        """
        top = hits[0] if hits else {}
        evidence_hits = [
            StepEvidenceHit(
                file_name=str(_field(hit, "file_name", "") or ""),
                headings=[str(item) for item in (_field(hit, "headings", []) or [])],
                text=str(_field(hit, "text", "") or ""),
            )
            for hit in hits[:MAX_EVIDENCE_HITS]
        ]
        record = StepEvidence(
            query=query,
            domain=domain,
            file_name=str(_field(top, "file_name", "") or ""),
            headings=[str(item) for item in (_field(top, "headings", []) or [])],
            hits=evidence_hits,
            failed=False,
        )
        return {
            "step_evidence": _merged_record(
                state,
                step_number,
                required=True,
                domain=domain,
                record=record,
                reason=reason,
            ),
        }

    def _record_failure(
        self,
        state: Any,
        step_number: int,
        attempts_used: int,
        query: str,
        domain: str,
        *,
        reason: str = "",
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
        :param reason: The step's evidence-requirement reason, when one was
            decided.
        :returns: The state update (evidence, domain, attempts, and the plan
            ask at the cap).
        """
        record = StepEvidence(query=query, domain=domain, failed=True)
        update: dict[str, Any] = {
            "step_evidence": _merged_record(
                state,
                step_number,
                required=True,
                domain=domain,
                attempts=attempts_used,
                record=record,
                reason=reason,
            ),
        }
        if attempts_used >= MAX_RETRIEVALS:
            # The cap is spent: raise the deterministic cannot-ground ask in
            # code (ADR-0065), blocking the step and setting the plan to
            # ``needs_input`` for the input HITL.  Below the cap the counted
            # failure stands alone and the next routing pass may retry.
            update.update(_blocked_plan_update(state, [step_number]))
        return update

    def _update_state(
        self,
        result: Any,
        state: Any,
        ctx: Any = None,
    ) -> dict[str, Any]:
        """Translate the single decision call into the state update.

        Also builds this round's inspection payload from the returned update
        and leaves it on the per-run *ctx* for :meth:`_get_inspect`, so the
        pane reports the records the round wrote rather than the stale copies
        on the input state.  The payload is optional UI metadata: a context
        that refuses the attribute does not change the state update.

        :param result: The parsed evidence decision from the base node.
        :param state: The graph state.
        :param ctx: The base node's per-run context, used to hand the
            inspection payload to :meth:`_get_inspect`.
        :returns: The retriever's state update, or ``{}`` when no decision was
            supplied.
        """
        if result is None:
            return {}
        update = self.retrieve(state, result)
        payload = self._inspect_payload(state, result, update, ctx)
        if payload is not None and ctx is not None:
            try:
                ctx.inspect_payload = payload
            except (AttributeError, ValueError):
                self.logger.debug("per-run context refused the inspection payload")
        if update.get("step_evidence"):
            notice_lines = _evidence_notice_lines(state, update)
            if notice_lines:
                self._emit_notice("\n".join(notice_lines))
        return update

    @override
    async def execute(  # ty: ignore[override-of-final-method]
        self, state: Any
    ) -> dict[str, Any]:
        """Return the pre-plan corpus coverage, or run the round's decision.

        Before any plan step is dispatched (the post-``Resetting state`` call,
        where :func:`_selected_steps` is empty) the node makes no LLM call and
        no lookup: it returns the deterministic ``corpus_coverage`` block the
        Planner reads for the run.  Every other invocation is a
        scientific-mode gate entry with a runnable batch and takes the
        unchanged in-round decision and lookup path.

        :param state: The graph state.
        :returns: ``{"corpus_coverage": <block>}`` for the pre-plan call, or
            the round's evidence update.
        """
        if _is_preplan_call(state):
            coverage = build_corpus_coverage(self.retriever_config)
            self.logger.debug(f"pre-plan corpus coverage: {len(coverage) = }")
            return {"corpus_coverage": coverage}
        return await super().execute(state)
