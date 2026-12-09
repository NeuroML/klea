#!/usr/bin/env python3
"""
Operating-mode decision node (ADR-0030).

Decides the operating mode (Scientific vs General) and the resulting
assurance level at task entry, and informs the user when a requested
mode cannot run instead of silently downgrading.

See ``devdocs/system/agent-general-path-control-flow.md`` and
``devdocs/system/api-sse-sequence.md``; ADRs 0030 and 0032.

File: klea_agent/nodes/mode_router.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from typing import Any, Literal, override

from klea_utils.nodes.abstract import (
    AbstractLangGraphNode,
    NodeStreamData,
    NodeStreamEvent,
)
from klea_utils.nodes.context import NodeContext

from klea_agent.schemas import KleaAgentState, Mode

logger = logging.getLogger(__name__)

#: Stable error code for a refused general -> scientific mode upgrade.
MODE_UPGRADE_REFUSED = "mode_upgrade_refused"

#: Fixed user-facing message for a refused general -> scientific upgrade.
#: Switching is one-way within a session (ADR-0030 invariant 5).
MODE_UPGRADE_REFUSED_MESSAGE = (
    "Cannot switch to scientific mode: this session is fixed to general mode. "
    "Start a new session with an approved curated knowledge source."
)

#: Reason recorded when the user downgrades to general without giving one.
MODE_DOWNGRADE_NOTE = (
    "Downgraded to general mode at your request. Earlier scientific results "
    "stay unverified."
)


def mode_upgrade_refused(mode: Mode | None, requested: str) -> bool:
    """Return whether *requested* upgrades a general-locked session.

    Switching is one-way within a session (ADR-0030 invariant 5): scientific
    may be downgraded to general with explicit permission, but a general-mode
    session can never be upgraded to scientific.

    :param mode: The checkpointed :class:`Mode`, or ``None``.
    :param requested: The requested mode string.
    :returns: ``True`` when the request must be refused.
    """
    resolved = getattr(mode, "resolved", "general")
    locked = bool(getattr(mode, "general_locked", False))
    refused = (
        (requested or "").strip().lower() == "scientific"
        and resolved == "general"
        and locked
    )
    logger.debug(
        f"mode_upgrade_refused: requested={requested} resolved={resolved} "
        f"general_locked={locked} -> {refused}"
    )
    return refused


def decide_mode(
    requested: str, *, source_available: bool
) -> tuple[Literal["general", "scientific"], str]:
    """Resolve the operating mode (ADR-0030).

    Returns a ``(resolved, note)`` pair:

    * explicit or default ``general``: ``resolved=general``.
    * ``scientific`` with an approved curated knowledge source:
      ``resolved=scientific``.  The ADR-0029 verification workflow is not
      wired yet, so verification/assurance tracking is deferred.
    * ``scientific`` without a curated source: does **not** silently
      downgrade.  ``resolved=general`` with a ``note`` explaining that
      verification cannot be established, so the graph informs the user
      and stops rather than produce a plausible but unverified scientific
      answer.

    :param requested: The explicit mode request (``general`` /
        ``scientific``).
    :param source_available: Whether an approved curated knowledge source is
        available (Scientific mode precondition, ADR-0030 invariant 1).
    :returns: ``(resolved, note)`` -- the resolved mode and a note when the
        request cannot be honoured.
    """
    requested = (requested or "general").strip().lower()
    logger.debug(
        "decide_mode: entry requested=%s source_available=%s",
        requested,
        source_available,
    )
    if requested == "scientific" and source_available:
        logger.debug(
            "decide_mode: branch scientific-with-source -> resolved=scientific note="
        )
        return ("scientific", "")
    if requested == "scientific":
        logger.debug(
            "decide_mode: branch scientific-without-source -> resolved=general "
            "with explanatory note (not silently downgraded)"
        )
        return (
            "general",
            (
                "Scientific mode requires an approved curated knowledge "
                "source, which is not configured. This task has not been "
                "run as a verified scientific workflow. Provide a curated "
                "source, or explicitly re-run in general mode."
            ),
        )
    logger.debug("decide_mode: branch general/default -> resolved=general")
    return ("general", "")


class ModeDecision(AbstractLangGraphNode[KleaAgentState, dict[str, Any], NodeContext]):
    """Decide the operating mode at task entry.

    Writes the resolution into the state (``mode.resolved``, plus
    ``mode.note`` when the request cannot be honoured) only -- this node
    emits no events.  The graph-level ``context`` stream event is derived
    from this state by :meth:`BaseLangGraph.context_snapshot`
    (ADR-0032): session context is a projection of state, and nodes
    cannot author ``context`` events themselves.
    """

    def __init__(
        self, logger: logging.Logger, label: str, *, source_available: bool = False
    ):
        """Initialise.

        :param logger: Logger instance
        :param label: Human-readable label for UI progress display
        :param source_available: Whether an approved curated knowledge
            source is configured (Scientific mode precondition).
        """
        super().__init__(logger, label)
        self._source_available = source_available

    @override
    async def execute(self, state: KleaAgentState) -> dict[str, Any]:
        """Resolve the mode, persisting the ask and the resolution."""
        ctx = NodeContext()
        self._pre_exec_stream(ctx)
        self.logger.debug(
            "ModeDecision.execute: entry requested=%s source_available=%s",
            state.mode.requested,
            self._source_available,
        )
        if mode_upgrade_refused(state.mode, state.mode.requested):
            # One-way switch (ADR-0030 invariant 5): a general-mode session
            # cannot be upgraded to scientific.  Record the fixed message in
            # ``note`` so the existing inform edge tells the user; the session
            # stays in general mode.
            logger.debug(
                f"ModeDecision.execute: refused upgrade to scientific "
                f"({MODE_UPGRADE_REFUSED})"
            )
            return {
                "mode": Mode(
                    requested=state.mode.requested,
                    resolved="general",
                    assurance="unverified",
                    note=MODE_UPGRADE_REFUSED_MESSAGE,
                    general_locked=True,
                )
            }
        resolved, note = decide_mode(
            state.mode.requested, source_available=self._source_available
        )
        self.logger.debug(
            "ModeDecision.execute: resolved requested=%s -> %s has_note=%s",
            state.mode.requested,
            resolved,
            bool(note),
        )
        # Result assurance is structured state (ADR-0030 invariant 4).  Every
        # result is unverified until the ADR-0029 verification workflow is
        # enforced; Scientific mode will be labelled verified only then, so an
        # unverified answer is never presented as verified.
        assurance: Literal["unverified", "verified"] = "unverified"
        # ADR-0030 invariant 5: general mode locks the session for good, so a
        # resolved general mode (a default task or an explicit downgrade)
        # raises the same one-way barrier.
        general_locked = state.mode.general_locked or resolved == "general"
        return {
            "mode": Mode(
                requested=state.mode.requested,
                resolved=resolved,
                assurance=assurance,
                note=note,
                general_locked=general_locked,
            )
        }


class ModeInformer(AbstractLangGraphNode[KleaAgentState, dict[str, Any], NodeContext]):
    """Inform the user when a requested mode cannot run.

    Terminal node for the ADR-0030 inform-or-restart branch: sets
    ``message_for_user`` to the mode ``note`` and stops (the task does
    not proceed to a plausible-but-unverified answer).
    """

    @override
    async def execute(self, state: KleaAgentState) -> dict[str, Any]:
        """Return the explanatory note as the final message."""
        ctx = NodeContext()
        self._pre_exec_stream(ctx)
        note = state.mode.note or "Scientific mode is unavailable."
        self.logger.debug(
            "ModeInformer.execute: entry resolved=%s has_note=%s",
            state.mode.resolved,
            bool(state.mode.note),
        )
        self.logger.debug("ModeInformer.execute: informing user about mode")
        info = NodeStreamData(heading="Mode", summary=note)
        self.write_custom_stream(
            NodeStreamEvent(type="inspect", node=self.label, data=info).model_dump()
        )
        return {"message_for_user": note}
