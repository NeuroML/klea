#!/usr/bin/env python3
"""
RAG chat API contract.

This is the *RAG's* API contract for the chat endpoints.  It defines
the request payload and routes ``/query`` / ``/query/stream`` through
the shared ``klea_utils.api.chat_core`` plumbing (session persistence,
model overrides, SSE framing).  RAG-specific contract changes (if any)
live here, not in klea_utils (ADR-0031).

The RAG chat lifecycle is documented in
``devdocs/system/api-sse-sequence.md``.

File: klea_rag/api/chat.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from typing import Any

from fastapi import APIRouter, Request, Response
from klea_utils.api import chat_common, chat_core
from klea_utils.api.options import OptionSpec, apply_options
from klea_utils.client_context import ClientContext
from pydantic import BaseModel, Field, field_validator

#: The entry options the RAG chat contract accepts, keyed by option name
#: (ADR-0066).  RAG declares no app-specific entry options today, so any
#: supplied option key is rejected as unknown instead of being silently
#: dropped.
RAG_OPTION_SPECS: dict[str, OptionSpec] = {}


class ChatPayload(BaseModel):
    query: str = Field(..., min_length=1)
    chat_id: str = Field(..., pattern=r"^[^:]+$")
    user_id: str = Field(default="", pattern=r"^[^:]*$")
    # Optional client-supplied runtime environment (cwd/env/interpreter) for
    # the session's bundled tool server.  Runtime-only and loopback-only.
    client_context: ClientContext | None = Field(
        default=None,
        description="Client environment for the bundled tool server (loopback only)",
    )
    # Optional app-defined entry options (ADR-0066): validated fail-closed
    # against RAG_OPTION_SPECS, so a key this app does not declare is a 422
    # instead of a silently dropped key.  Empty means absent.
    options: dict[str, Any] = Field(
        default_factory=dict,
        description="Entry options, validated against the RAG's option table",
    )

    @field_validator("options")
    @classmethod
    def _validate_options(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Validate ``options`` against the RAG's declared option table.

        :param value: The request's ``options`` mapping.
        :returns: The unchanged mapping (the extras are built in
            :func:`_extra_state`).
        :raises ValueError: On an unknown option, a non-string key or a value
            the option rejects.
        """
        apply_options(value, RAG_OPTION_SPECS)
        return value


def _extra_state(payload: ChatPayload) -> dict[str, Any]:
    """Build the graph's initial-state extras from the payload.

    RAG declares no entry options yet: the payload's ``options`` mapping is
    validated through :func:`klea_utils.api.options.apply_options` and mapped
    onto the extras a graph invocation receives (ADR-0066); an empty result is
    passed as ``None``.

    :param payload: The validated chat payload.
    :returns: Extra state fields passed to :class:`~klea_utils.graph.base.BaseLangGraph`
        invocation methods, or ``{}`` when the request carries no options.
    """
    return apply_options(payload.options, RAG_OPTION_SPECS)


def create_chat_router() -> APIRouter:
    """Create an APIRouter with ``/query`` and ``/query/stream`` endpoints.

    The RAG's chat contract: request body is :class:`ChatPayload`,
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
            extra_state=_extra_state(payload) or None,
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
            extra_state=_extra_state(payload) or None,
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
