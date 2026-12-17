#!/usr/bin/env python3
"""
Agent chat API contract.

This is the *agent's* API contract for the chat endpoints.  It defines
the request payload and routes ``/query`` / ``/query/stream`` through
the shared ``klea_utils.api.chat_core`` plumbing (session persistence,
model overrides, SSE framing).  Agent-specific state (e.g. an operating
``mode`` field on the payload) will be added here, not in klea_utils
(ADR-0031).

The agent's chat lifecycle (HITL interrupt/resume, mode context event) is
documented in ``devdocs/system/api-sse-sequence.md``.

File: klea_agent/api/chat.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from typing import Any, Literal

from fastapi import APIRouter, Request, Response
from klea_utils.api import chat_common, chat_core
from klea_utils.api.options import OptionSpec, apply_options
from klea_utils.client_context import ClientContext
from klea_utils.mcp.access import AccessLevel
from pydantic import BaseModel, Field, field_validator, model_validator

#: Operating modes the agent accepts (ADR-0030); the ``mode`` payload field is
#: sugar over the same table (ADR-0066).
_CHAT_MODES = ("general", "scientific")

#: Tool access levels the agent accepts (ADR-0037); the ``access_level`` payload
#: field is sugar over the same table (ADR-0066).
_ACCESS_LEVELS = ("read_only", "full")


def _option_text(raw: Any, allowed: tuple[str, ...]) -> str:
    """Normalise one option value and check it against the allowed values.

    :param raw: The raw request value: a string, or a member of a ``str`` enum
        such as :class:`~klea_utils.mcp.access.AccessLevel`.
    :param allowed: The accepted values, in error-message order.
    :returns: The stripped value, a member of ``allowed``.
    :raises ValueError: When the value is not a string or is not accepted.
    """
    value = getattr(raw, "value", raw)
    if not isinstance(value, str):
        raise ValueError(f"expected a string, got {type(raw).__name__}")  # noqa: TRY004 - fail-closed ValueError contract
    text = value.strip()
    if text not in allowed:
        raise ValueError(f"expected one of {', '.join(allowed)}; got {raw!r}")
    return text


def _mode_option(raw: Any) -> str:
    """Validate the ``mode`` option value.

    :param raw: The raw option value from the request.
    :returns: The validated operating mode.
    :raises ValueError: When the value is not an accepted mode.
    """
    return _option_text(raw, _CHAT_MODES)


def _access_level_option(raw: Any) -> str:
    """Validate the ``access_level`` option value.

    :param raw: The raw option value from the request.
    :returns: The validated access level.
    :raises ValueError: When the value is not an accepted access level.
    """
    return _option_text(raw, _ACCESS_LEVELS)


#: The entry options the agent chat contract accepts, keyed by option name
#: (ADR-0066).  The ``mode`` and ``access_level`` payload fields are sugar over
#: this same table, so a field and its option can never drift apart.
AGENT_OPTION_SPECS: dict[str, OptionSpec] = {
    "mode": OptionSpec(
        parse=_mode_option,
        to_extra_state=lambda value: {"mode": {"requested": value}},
    ),
    "access_level": OptionSpec(
        parse=_access_level_option,
        to_extra_state=lambda value: {"access_level": value},
    ),
}


class ChatPayload(BaseModel):
    query: str = Field(
        default="",
        description="User query text; omit (leave empty) when resuming",
    )
    chat_id: str = Field(..., pattern=r"^[^:]+$")
    user_id: str = Field(default="", pattern=r"^[^:]*$")
    # Resume the chat's last failed run from its checkpoint instead of
    # starting a new turn: the graph is invoked with ``None`` (no query) and
    # the failed node re-runs.  A resume carries no query.
    resume: bool = Field(
        default=False,
        description="Resume the last failed run for this chat (no query)",
    )
    # Answer a pending HITL interrupt (ADR-0046): the resume mapping, e.g.
    # ``{"answers": [...]}`` for a needs_input ask or
    # ``{"decision": "approve"|"revise", "feedback": "..."}`` for a plan
    # review.  ``action`` defaults to ``answer``.
    interrupt_response: dict[str, Any] | None = Field(
        default=None,
        description="Answer a pending HITL interrupt (the resume mapping)",
    )
    # The id of the interrupt being answered; a mismatch with the thread's
    # pending interrupt is rejected as stale.
    interrupt_id: str | None = Field(
        default=None,
        description="Id of the pending interrupt being answered",
    )
    # Cancel the pending HITL interrupt instead of answering it (a terminal
    # run).
    interrupt_cancel: bool = Field(
        default=False,
        description="Cancel the pending HITL interrupt (no query)",
    )
    # Operating-mode request passed into the graph's initial state
    # (ADR-0030); optional: omitting it keeps the session's checkpointed
    # ``Mode``.  The resolved mode comes back as a ``context`` event on the
    # stream.
    mode: Literal["general", "scientific"] | None = Field(
        default=None,
        description=(
            "Requested operating mode; omit to keep the session's checkpointed "
            "mode (scientific requires a curated source)"
        ),
    )
    # Optional per-request tool access level (ADR-0037); ``None`` leaves the
    # app config ``general.access_level`` in charge.
    access_level: AccessLevel | None = Field(
        default=None,
        description="Tool access level override: 'read_only' or 'full'",
    )
    # Optional client-supplied runtime environment (cwd/env/interpreter) for
    # the session's bundled tool server.  Runtime-only and loopback-only.
    client_context: ClientContext | None = Field(
        default=None,
        description="Client environment for the bundled tool server (loopback only)",
    )
    # Optional app-defined entry options (ADR-0066): validated fail-closed
    # against AGENT_OPTION_SPECS, so an unknown key or a bad value is a 422
    # instead of a silently dropped key.  Empty means absent.
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Entry options, validated against the agent's option table",
    )

    @field_validator("options")
    @classmethod
    def _validate_options(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Validate ``options`` against the agent's declared option table.

        :param value: The request's ``options`` mapping.
        :returns: The unchanged mapping (the extras are built in
            :func:`_extra_state`).
        :raises ValueError: On an unknown option, a non-string key or a value
            the option rejects.
        """
        apply_options(value, AGENT_OPTION_SPECS)
        return value

    @model_validator(mode="after")
    def _validate_action(self) -> "ChatPayload":
        """Require exactly one action; only a plain query carries text/options."""
        text = self.query.strip()
        actions = [
            name
            for name, flag in (
                ("resume", self.resume),
                ("interrupt_response", self.interrupt_response is not None),
                ("interrupt_cancel", self.interrupt_cancel),
            )
            if flag
        ]
        if len(actions) > 1:
            raise ValueError(
                "provide only one of resume, interrupt_response, interrupt_cancel"
            )
        if actions and self.options:
            raise ValueError(
                "options cannot be combined with resume, interrupt_response, "
                "interrupt_cancel"
            )
        if actions:
            if text:
                raise ValueError("query must be empty for resume/interrupt actions")
            if self.interrupt_id is not None and not (
                self.interrupt_response is not None or self.interrupt_cancel
            ):
                raise ValueError("interrupt_id requires an interrupt action")
        elif not text:
            raise ValueError(
                "query is required unless resuming or answering an interrupt"
            )
        return self


def _extra_state(payload: ChatPayload) -> dict[str, Any]:
    """Build the graph's initial-state extras from the payload.

    The ``mode`` and ``access_level`` fields are sugar over the agent's option
    table, so both are mapped through
    :func:`klea_utils.api.options.apply_options`; the payload's ``options``
    mapping then overrides them, so an ``options`` entry beats the equivalent
    field (ADR-0066).

    :param payload: The validated chat payload.
    :returns: Extra state fields passed to :class:`~klea_utils.graph.base.BaseLangGraph`
        invocation methods (optional ``mode.requested`` when the client
        explicitly requests a mode, optional ``access_level``).
    """
    fields: dict[str, Any] = {}
    if payload.mode is not None:
        fields["mode"] = payload.mode
    if payload.access_level is not None:
        fields["access_level"] = payload.access_level
    extra = apply_options(fields, AGENT_OPTION_SPECS)
    extra.update(apply_options(payload.options, AGENT_OPTION_SPECS))
    return extra


def create_chat_router() -> APIRouter:
    """Create an APIRouter with ``/query`` and ``/query/stream`` endpoints.

    The agent's chat contract: request body is :class:`ChatPayload`,
    streaming events come from the shared ``klea_utils.api.chat_core``
    plumbing.  The router reads the graph instance and session store
    from ``request.app.state`` (set by :func:`klea_utils.api.app.make_app`).
    """
    router = APIRouter()

    @router.post("/query")
    async def query(request: Request, payload: ChatPayload):
        message = await chat_core.run_query(
            request,
            query=payload.query,
            user_id=payload.user_id,
            chat_id=payload.chat_id,
            resume=payload.resume,
            interrupt_response=payload.interrupt_response,
            interrupt_cancel=payload.interrupt_cancel,
            interrupt_id=payload.interrupt_id,
            extra_state=_extra_state(payload),
            client_context=payload.client_context,
        )
        return {"result": message}

    @router.post("/query/stream")
    async def query_stream(request: Request, payload: ChatPayload):
        return await chat_core.stream_response(
            request,
            query=payload.query,
            user_id=payload.user_id,
            chat_id=payload.chat_id,
            resume=payload.resume,
            interrupt_response=payload.interrupt_response,
            interrupt_cancel=payload.interrupt_cancel,
            interrupt_id=payload.interrupt_id,
            extra_state=_extra_state(payload),
            client_context=payload.client_context,
        )

    @router.post("/query/cancel", status_code=204)
    async def query_cancel(
        request: Request, payload: chat_common.CancelPayload
    ) -> Response:
        """Cancel the chat's active run (idempotent; 204 always)."""
        chat_common.cancel_run(request, payload.user_id, payload.chat_id)
        return Response(status_code=204)

    return router
