#!/usr/bin/env python3
"""
Shared chat endpoint runners.

This module provides the *generic* plumbing the chat endpoints
(``/query`` and ``/query/stream``) all need: readiness checks, session
persistence, per-request model overrides, SSE framing, and error
handling.  The API contract itself is app-specific -- each app's
``api/chat.py`` defines its own ``ChatPayload`` model and its own
endpoint functions, wired through the runners here, so the router can
expose whichever fields the app contract needs (e.g. the agent's
``mode``) without growing this shared module.

The ``enrich`` hook lets an app inject app-level events into the SSE
stream (for example a ``context`` event carrying the agent operating
mode), while the shared framing stays here.

The ordered request/lifecycle view of this module is documented in
``devdocs/system/api-sse-sequence.md``; the emitted event catalogue is
``devdocs/system/streams.md``.  Keep both in sync when the contract changes.

Supporting helpers live in focused modules:
:mod:`klea_utils.api.chat_common` (app-state, thread identity, cancel),
:mod:`klea_utils.api.overrides` (model overrides/credentials), and
:mod:`klea_utils.api.hitl` (human-in-the-loop, ADR-0046).

File: klea_utils/api/chat_core.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

import asyncio
import contextlib
import json
import logging
import traceback
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Mapping
from datetime import datetime
from typing import Any

from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from klea_utils.api.chat_common import (
    _active_runs,
    _ensure_thread_free,
    _graph_and_store,
    thread_id_for,
)
from klea_utils.api.hitl import (
    _interrupt_event_question,
    _interrupt_question,
    _pending_interrupts,
    _prepare_chat_request,
    _review_plan_rows,
)
from klea_utils.api.overrides import resolve_model_overrides
from klea_utils.api.sessions_db import SessionStore
from klea_utils.client_context import ClientContext, validate_client_context
from klea_utils.commands.common import parse_command
from klea_utils.errors import ClientContextError
from klea_utils.plogging import mask_sensitive
from klea_utils.ui.stream_events import TOOL_ROUND_SECTION_KEY, stopped_tool_entries

logger = logging.getLogger(__name__)


def _command_persist_mode(graph: Any, query: str | None) -> bool | None:
    """Return a command query's persistence, or ``None`` when not a command.

    Commands are ephemeral by default (their graph-state change is
    checkpointed, but no chat rows are written); a command with
    ``persists="message"`` is recorded like a normal turn.  A ``None`` result
    means the query is not a command (or the app has no command framework, e.g.
    RAG), so the caller persists normally.

    :param graph: The app graph (carries ``command_registry`` when it uses the
        session-command framework).
    :param query: The user query, or ``None`` on a resume.
    :returns: ``True`` (command that persists), ``False`` (ephemeral command),
        or ``None`` (not a command).
    """
    if not query:
        return None
    parsed = parse_command(query)
    if parsed is None:
        return None
    registry = getattr(graph, "command_registry", None)
    if registry is None:
        return None
    command = registry.get(parsed.name) if parsed.name else None
    return bool(command is not None and command.persists == "message")


def _validated_client_context(
    request: Request, client_context: ClientContext | None
) -> ClientContext | None:
    """Validate a request's client context, mapping failures to HTTP errors.

    The context is only accepted from a loopback peer; a non-loopback peer is
    a 403, while a malformed context is a 400.

    :param request: The incoming request (for the peer host).
    :param client_context: The request's parsed client context, or ``None``.
    :returns: The validated context, or ``None``.
    :raises HTTPException: 403 for a non-loopback peer, 400 when malformed.
    """
    peer_host = request.client.host if request.client else None
    try:
        return validate_client_context(client_context, peer_host=peer_host)
    except ClientContextError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _context_for_logging(context: Mapping[str, Any]) -> dict[str, Any]:
    """Return a log-safe copy of the assembled runtime context.

    Client environment values are never logged: the client-context slice is
    reduced to cwd/interpreter/env-key count.  Model overrides are masked by
    :func:`klea_utils.plogging.mask_sensitive` as before.
    """
    safe = dict(context)
    client_context = safe.get("client_context")
    if isinstance(client_context, Mapping):
        safe["client_context"] = {
            "cwd": client_context.get("cwd"),
            "interpreter": client_context.get("interpreter"),
            "env_keys": len(client_context.get("env") or {}),
        }
    return mask_sensitive(safe)


#: Idle gap, in seconds, after which :func:`_heartbeat` emits a ``ping`` SSE
#: frame.  A long-running tool (e.g. ``run_command``) emits no graph events
#: while it runs, so without a heartbeat the client's idle read timeout (300 s
#: in ``sse.py``) and intermediary proxies drop the stream.  15 s is well below
#: both.
HEARTBEAT_INTERVAL_SECONDS = 15.0

#: Event types persisted per chat for hydration (ADR-0032 update): the pane
#: events the frontends replay to rebuild the inspection/status panes on load.
#: The transcript is hydrated from ``messages`` (``complete``/``tool`` are
#: stored there); ``context`` and ``usage`` are checkpointed state with their
#: own projection endpoints (``GET .../context``); ``progress``/``ping`` are
#: transient.
_HYDRATION_EVENT_TYPES = frozenset({"inspect", "state"})


def _tool_event_messages(event: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Return transcript rows for a ``tool`` event's renderable entries.

    A ``tool`` event carries chat-renderable output (a file-edit diff, an
    image, command output, ...) per entry.  Each entry is persisted as a
    ``messages`` row (``role="tool"``) so a reloaded chat shows the same
    blocks as the live stream; the rendering keys are stored in the row's
    ``metadata`` (the ``messages`` table's ``content`` holds the text
    fallback), mirroring the frontend reducer
    (``klea_utils/ui/stream_events.py``).

    :param event: A streamed ``tool`` event.
    :returns: One row per entry that has rendered content, else ``[]``.
    """
    rows: list[dict[str, Any]] = []
    for entry in event.get("data", {}).get("tools", []):
        if not entry.get("data") and not entry.get("display"):
            continue
        rows.append(
            {
                "role": "tool",
                "content": entry.get("display", ""),
                "metadata": {
                    "header": entry.get("header", entry.get("title", "")),
                    "mime": entry.get("mime", ""),
                    "data": entry.get("data", ""),
                    "meta": entry.get("meta", {}),
                    "is_error": bool(entry.get("is_error", False)),
                },
            }
        )
    return rows


# ---------------------------------------------------------------------------
# SSE framing
# ---------------------------------------------------------------------------


def _error_frame(message: str, error_type: str, *, resumable: bool) -> str:
    """Return one SSE ``error`` frame, with a ``resumable`` hint.

    ``resumable`` tells the client it can retry the same run from the
    checkpoint (see the graph fault-tolerance note); it is false when there
    is nothing to resume.
    """
    return (
        "data: "
        + json.dumps(
            {
                "type": "error",
                "message": message,
                "error_type": error_type,
                "node": "",
                "resumable": resumable,
            }
        )
        + "\n\n"
    )


async def _heartbeat(
    events: AsyncIterator[dict], interval: float
) -> AsyncGenerator[dict, None]:
    """Yield *events*, interleaving ``ping`` frames during idle gaps.

    The graph emits nothing while a long-running node (e.g. a tool) is
    executing, so the client's idle read timeout would drop the stream.  This
    wrapper keeps the connection warm: it reads the next graph event in a
    separate task and, when none arrives within *interval* seconds, yields a
    ``{"type": "ping"}`` frame before waiting again.

    The in-flight ``__anext__`` task is preserved across timeouts and never
    cancelled by the heartbeat itself (so the running node/tool is not
    interrupted); ``asyncio.wait`` is used rather than ``asyncio.wait_for``/
    ``asyncio.timeout``, which would cancel it.  On early close (client
    disconnect or Stop) the pending read is cancelled and the source generator
    is closed, so cancellation still propagates into the graph.

    :param events: The graph's (or ``enrich``-wrapped) event async iterator.
    :param interval: Seconds of inactivity before a ``ping`` is emitted.
    :yields: The source events, plus periodic ``ping`` events.
    """
    aiter = events.__aiter__()
    pending = asyncio.ensure_future(aiter.__anext__())
    try:
        while True:
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                logger.debug(
                    "SSE heartbeat: no event for %.1fs, emitting ping", interval
                )
                yield {"type": "ping"}
                continue
            try:
                event = pending.result()
            except StopAsyncIteration:
                break
            yield event
            pending = asyncio.ensure_future(aiter.__anext__())
    finally:
        if not pending.done():
            pending.cancel()
        with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending
        aclose = getattr(aiter, "aclose", None)
        if aclose is not None:
            # Best-effort: never let a failing close mask the real outcome.
            with contextlib.suppress(Exception):
                await aclose()


# ---------------------------------------------------------------------------
# Endpoint runners
# ---------------------------------------------------------------------------


async def _session_chat_name(store: Any, user_id: str, chat_id: str) -> str:
    """Return the chat's display name for export filenames.

    Reads the stored title from the session store and falls back to *chat_id*
    when the chat row is missing or untitled.  The lookup is best-effort: a
    failure must never break a run, so it degrades to the chat id.

    :param store: The session store.
    :param user_id: Persistent user identifier.
    :param chat_id: Chat conversation identifier.
    :returns: A non-empty chat name.
    """
    try:
        chat = await store.aget_chat(user_id, chat_id)
    except Exception as e:  # noqa: BLE001 - chat identity is best-effort
        logger.warning("chat name lookup failed for %s:%s: %s", user_id, chat_id, e)
        chat = None
    title = str((chat or {}).get("title") or "").strip()
    return title or chat_id


async def run_query(
    request: Request,
    *,
    query: str | None = None,
    user_id: str,
    chat_id: str,
    resume: bool = False,
    interrupt_response: Mapping[str, Any] | None = None,
    interrupt_cancel: bool = False,
    interrupt_id: str | None = None,
    extra_state: dict[str, Any] | None = None,
    context_fields: dict[str, Any] | None = None,
    client_context: ClientContext | None = None,
) -> str:
    """Run the graph via ``run_graph_invoke`` and persist the exchange.

    Applies the stored per-chat model overrides for the duration of the
    call (via the LangGraph Runtime context, ADR-0033), maps graph errors
    onto HTTP status codes, and writes the user turn when the run starts and
    the assistant reply on success (so a failed turn is recorded and a
    resume completes it without duplication).

    :param request: Request carrying ``app.state.graph`` / ``chat_sessions``
    :param query: User query text; required unless *resume* is true, and
        must be empty when *resume* is true
    :param user_id: Persistent user identifier
    :param chat_id: Chat conversation identifier
    :param resume: Resume the thread's last failed run from its checkpoint
        (invoked with ``None``; no user turn is written)
    :param interrupt_response: Answer a pending HITL interrupt (ADR-0046); the
        mapping is passed as ``Command(resume=...)`` and recorded as the user
        turn.
    :param interrupt_cancel: Cancel a pending HITL interrupt (a terminal run).
    :param interrupt_id: Optional id of the interrupt being answered; a
        mismatch with the pending interrupt is rejected as stale.
    :param extra_state: Optional app-specific initial state fields passed
        to the graph invocation (e.g. the agent's operating ``mode``
        request).  Ignored on resume.
    :param context_fields: Optional app-defined per-run context fields that
        the plumbing forwards together with the framework-provided
        ``model_overrides`` slice (ADR-0033).  The assembled dict is
        coerced/validated against the app's registered ``context_schema``
        at the graph boundary; ``KleaRunContext`` is ``extra="allow"`` (or
        the app subclasses it for typed fields).  Apps wire frontend
        payload fields through this generic hook instead of forking
        ``chat_core``.
    :param client_context: Optional client-supplied environment for this run
        (cwd/env/interpreter).  Accepted from loopback peers only; placed in
        the runtime context (never in graph state) for the bundled tool
        server.
    :returns: The assistant's answer text

    :note: ``POST /query`` returns only the answer string; the session
        context (operating mode etc., ADR-0032) is not included.  It is
        not produced on the bare ``ainvoke`` path (``run_graph_invoke``)
        -- fetch it via ``/query/stream`` ``context`` events or the
        hydration endpoint ``GET /chat/{user_id}/{chat_id}/context``.
    :raises HTTPException: 400 on a missing/extra query, an empty resume,
        or ``ValueError``; 503 on ``RuntimeError``; 500 on any other failure
    """
    # Lazy: BaseLangGraph is the base class for all graphs; EmptyInputError is
    # only needed when a resume finds nothing to continue.
    from langgraph.errors import EmptyInputError

    from klea_utils.graph.base import BaseLangGraph

    graph: BaseLangGraph
    store: SessionStore
    graph, store = _graph_and_store(request)
    validated_client_context = _validated_client_context(request, client_context)
    thread_id = thread_id_for(user_id, chat_id)
    logger.debug(
        "run_query(user_id=%s chat_id=%s) thread=%s resume=%s context_fields=%s",
        user_id,
        chat_id,
        thread_id,
        resume,
        list((context_fields or {}).keys()),
    )

    _action, graph_input, user_turn = await _prepare_chat_request(
        graph,
        thread_id=thread_id,
        query=query,
        resume=resume,
        interrupt_response=interrupt_response,
        interrupt_cancel=interrupt_cancel,
        interrupt_id=interrupt_id,
    )

    # A command turn is ephemeral by default (ADR-0047): its state change is
    # checkpointed, but no chat rows are written.
    ephemeral_command = _command_persist_mode(graph, query) is False
    await store.acreate_chat(user_id, chat_id)
    chat_name = await _session_chat_name(store, user_id, chat_id)
    run_configurable: dict[str, Any] = {"chat_name": chat_name, "chat_id": chat_id}
    logger.debug(f"run_query: {chat_name = } {chat_id = }")
    if user_turn and not ephemeral_command:
        # Record the user turn when the run starts (not only on success), so
        # a turn that fails mid-run is still visible and retryable.
        await store.aadd_message(user_id, chat_id, "user", user_turn)

    # Per-run runtime context (ADR-0033): the framework provides the stored
    # per-chat ``model_overrides`` slice; apps may add their own fields via
    # ``context_fields``.  The plain dict is coerced/validated against the
    # app's ``context_schema`` at the graph boundary (passing a model
    # *instance* here would skip that coercion, so chat_core stays
    # agnostic -- apps that diverge override the node layer, not the
    # runner).
    overrides = await asyncio.to_thread(
        resolve_model_overrides, graph, store, user_id, chat_id
    )
    context: dict[str, Any] = {
        **(context_fields or {}),
        "model_overrides": overrides or {},
    }
    if validated_client_context is not None:
        context["client_context"] = validated_client_context.model_dump()
    logger.debug(
        "run_query: assembled runtime context=%s", _context_for_logging(context)
    )

    # Single-flight per thread: reject a second run while one is in flight,
    # then register this task so a concurrent cancel can reach it.  Cleared
    # once the run returns (or raises), so the thread is reusable.
    registry = _active_runs(request)
    _ensure_thread_free(registry, thread_id)
    task = asyncio.current_task()
    if task is not None:
        registry.register(thread_id, task)
    try:
        result = await graph.run_graph_invoke(
            graph_input,
            thread_id,
            extra_state=extra_state,
            context=context,
            configurable=run_configurable,
        )
        pending = await _pending_interrupts(graph, thread_id)
        if pending:
            # The run paused for human input: persist the question and return
            # it (there is no final answer yet).
            question = _interrupt_question(pending[0])
            if not ephemeral_command:
                await store.aadd_message(user_id, chat_id, "assistant", question)
                # A review pause also carries the plan sections it asks about;
                # persist them as notice rows so a reloaded chat shows them.
                value = getattr(pending[0], "value", None)
                rows = _review_plan_rows(value)
                if rows:
                    try:
                        await store.aadd_messages(user_id, chat_id, rows)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("failed to persist review plan rows: %s", e)
            logger.info(
                "run_query(user_id=%s chat_id=%s): paused for input",
                user_id,
                chat_id,
            )
            return question
        message = result if isinstance(result, str) else str(result)
        if not ephemeral_command:
            await store.aadd_message(user_id, chat_id, "assistant", message)
        logger.info(
            "run_query(user_id=%s chat_id=%s): answer %d chars",
            user_id,
            chat_id,
            len(message),
        )
    except EmptyInputError as e:
        logger.warning(
            "run_query: resume requested but nothing to resume for thread=%s: %s",
            thread_id,
            e,
        )
        raise HTTPException(status_code=400, detail="Nothing to resume for this chat.")
    except ValueError as e:
        logger.warning(f"Bad request: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        logger.warning(f"Service not ready: {e}")
        raise HTTPException(status_code=503, detail=str(e))
    except Exception as e:  # noqa: BLE001
        logger.error(f"{e}\n{traceback.format_exc()}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        registry.clear(thread_id)

    return message


async def stream_response(
    request: Request,
    *,
    query: str | None = None,
    user_id: str,
    chat_id: str,
    resume: bool = False,
    interrupt_response: Mapping[str, Any] | None = None,
    interrupt_cancel: bool = False,
    interrupt_id: str | None = None,
    enrich: Callable[[AsyncIterator[dict]], AsyncIterator[dict]] | None = None,
    extra_state: dict[str, Any] | None = None,
    context_fields: dict[str, Any] | None = None,
    client_context: ClientContext | None = None,
) -> StreamingResponse:
    """Return a ``/query/stream`` SSE response for the graph's events.

    Applies the stored per-chat model overrides for the duration of the
    stream and writes the user turn when the run starts and the assistant
    reply on the ``complete`` event, so a turn that fails mid-run is still
    recorded and can be retried.  Graph failures become ``error`` SSE events
    (with a ``resumable`` hint) instead of dropping the stream.

    :param request: Request carrying ``app.state.graph`` / ``chat_sessions``
    :param query: User query text; required unless *resume* is true, and
        must be empty when *resume* is true
    :param user_id: Persistent user identifier
    :param chat_id: Chat conversation identifier
    :param resume: Resume the thread's last failed run from its checkpoint.
        The graph is invoked with ``None`` (no query) and the failed node is
        re-run; no user turn is written.
    :param interrupt_response: Answer a pending HITL interrupt (ADR-0046); the
        mapping is passed as ``Command(resume=...)`` and recorded as the user
        turn.
    :param interrupt_cancel: Cancel a pending HITL interrupt (a terminal run).
    :param interrupt_id: Optional id of the interrupt being answered; a
        mismatch with the pending interrupt is rejected as stale.
    :param enrich: Optional async-generator wrapper applied to the raw
        ``run_graph_astream_events`` event stream before framing.  Apps
        use it to inject app-specific events (e.g. a ``context`` event
        with the operating mode) or filter events.  When
        ``None``, every graph event is emitted unchanged.
    :param extra_state: Optional app-specific initial state fields passed
        to the graph invocation (e.g. the agent's operating ``mode``
        request).  Ignored on resume.
    :param context_fields: Optional app-defined per-run context fields that
        the plumbing forwards together with the framework-provided
        ``model_overrides`` slice (ADR-0033).  The assembled dict is
        coerced/validated against the app's registered ``context_schema``
        at the graph boundary; ``KleaRunContext`` is ``extra="allow"`` (or
        the app subclasses it for typed fields).  Apps wire frontend
        payload fields through this generic hook instead of forking
        ``chat_core``.
    :param client_context: Optional client-supplied environment for this run
        (cwd/env/interpreter).  Accepted from loopback peers only; placed in
        the runtime context (never in graph state) for the bundled tool
        server.
    :returns: A :class:`fastapi.responses.StreamingResponse` SSE stream
    """
    # Lazy: BaseLangGraph is the base class for all graphs; EmptyInputError is
    # only needed when a resume finds nothing to continue.
    from langgraph.errors import EmptyInputError

    from klea_utils.graph.base import BaseLangGraph

    graph: BaseLangGraph
    store: SessionStore
    graph, store = _graph_and_store(request)
    validated_client_context = _validated_client_context(request, client_context)
    thread_id = thread_id_for(user_id, chat_id)
    logger.debug(
        "stream_response(user_id=%s chat_id=%s) thread=%s resume=%s context_fields=%s",
        user_id,
        chat_id,
        thread_id,
        resume,
        list((context_fields or {}).keys()),
    )

    _action, graph_input, user_turn = await _prepare_chat_request(
        graph,
        thread_id=thread_id,
        query=query,
        resume=resume,
        interrupt_response=interrupt_response,
        interrupt_cancel=interrupt_cancel,
        interrupt_id=interrupt_id,
    )

    # A command turn is ephemeral by default (ADR-0047); see run_query.
    ephemeral_command = _command_persist_mode(graph, query) is False
    await store.acreate_chat(user_id, chat_id)
    chat_name = await _session_chat_name(store, user_id, chat_id)
    run_configurable: dict[str, Any] = {"chat_name": chat_name, "chat_id": chat_id}
    logger.debug(f"stream_response: {chat_name = } {chat_id = }")
    if user_turn and not ephemeral_command:
        # Record the user turn when the run starts (not on completion), so a
        # turn that fails mid-run is still visible and retryable; the
        # assistant row is written on ``complete``.
        await store.aadd_message(user_id, chat_id, "user", user_turn)

    # Per-run runtime context (ADR-0033): same assembly as run_query -- the
    # framework's ``model_overrides`` slice plus any app ``context_fields``,
    # forwarded as a plain dict for boundary coercion/validation.
    overrides = await asyncio.to_thread(
        resolve_model_overrides, graph, store, user_id, chat_id
    )
    context: dict[str, Any] = {
        **(context_fields or {}),
        "model_overrides": overrides or {},
    }
    if validated_client_context is not None:
        context["client_context"] = validated_client_context.model_dump()
    logger.debug(
        "stream_response: assembled runtime context=%s", _context_for_logging(context)
    )

    # Single-flight per thread, checked before the response is returned so a
    # concurrent request gets a clean 409 rather than a second graph run.  The
    # task is registered inside ``event_stream`` (the generator runs in its
    # own task, which is the handle a cancel must reach) and cleared in its
    # ``finally``; ``register`` also adds a done-callback as a leak backstop.
    registry = _active_runs(request)
    _ensure_thread_free(registry, thread_id)

    async def event_stream():
        logger.debug("stream_response: starting event stream for thread=%s", thread_id)
        task = asyncio.current_task()
        if task is not None:
            registry.register(thread_id, task)
        # Pane events persisted for hydration (ADR-0032 update); a new turn
        # opens a per-query section with a ``query`` marker, mirroring the
        # frontend's live marker.  Flushed once the run ends (or is cancelled).
        pane_events: list[dict[str, Any]] = []
        if user_turn:
            pane_events.append(
                {
                    "type": "query",
                    "text": user_turn,
                    "stamp": datetime.now().astimezone().strftime("%X"),
                }
            )
        # The last tool-round status section, and whether the client stopped
        # the run: a stop mid-round records the calls left running.
        tool_round: dict[str, Any] | None = None
        stopped = False
        try:
            raw_events = graph.run_graph_astream_events(
                graph_input,
                thread_id,
                extra_state=extra_state,
                context=context,
                configurable=run_configurable,
            )
            events = raw_events if enrich is None else enrich(raw_events)
            # Keep the SSE connection warm while a long-running node (e.g. a
            # tool) emits nothing, so the client's idle read timeout does not
            # drop the stream mid-task.
            events = _heartbeat(events, HEARTBEAT_INTERVAL_SECONDS)
            # ``aclosing`` guarantees the heartbeat wrapper (and the graph
            # generator beneath it) is closed on every exit path, including the
            # generator finalisation Starlette performs after a client
            # disconnect.
            async with contextlib.aclosing(events) as stream_events:
                async for event in stream_events:
                    t = event.get("type")
                    if t == "interrupt":
                        # The run paused for human input: persist the question
                        # so a reloaded chat shows it (the answer is a later
                        # user turn).
                        if not ephemeral_command:
                            await store.aadd_message(
                                user_id,
                                chat_id,
                                "assistant",
                                _interrupt_event_question(event),
                            )
                            # A review pause also carries the plan sections it
                            # asks about; persist them as notice rows so a
                            # reloaded chat shows them.
                            rows = _review_plan_rows(event.get("data"))
                            if rows:
                                try:
                                    await store.aadd_messages(user_id, chat_id, rows)
                                except Exception as e:  # noqa: BLE001
                                    logger.warning(
                                        "failed to persist review plan rows: %s", e
                                    )
                        logger.info(
                            "stream_response(user_id=%s chat_id=%s): paused for input",
                            user_id,
                            chat_id,
                        )
                    elif t == "complete":
                        # The run finished: nothing is left running.
                        tool_round = None
                        if not ephemeral_command:
                            await store.aadd_message(
                                user_id,
                                chat_id,
                                "assistant",
                                event.get("message_for_user", ""),
                            )
                        logger.info(
                            "stream_response(user_id=%s chat_id=%s): complete",
                            user_id,
                            chat_id,
                        )
                    elif t == "tool":
                        # Chat-renderable tool output (e.g. a file-edit diff):
                        # persist each entry as a transcript row so a reloaded
                        # chat shows the same blocks as the live stream.
                        if not ephemeral_command:
                            rows = _tool_event_messages(event)
                            if rows:
                                await store.aadd_messages(user_id, chat_id, rows)
                    elif t == "notice":
                        # A concise user-facing progress note (evaluator
                        # verdict/reasoning conclusion), persisted as a
                        # transcript row.  It is not graph conversation memory.
                        data = event.get("data") or {}
                        content = str(
                            data.get("summary")
                            or (data.get("details") or {}).get("content")
                            or ""
                        ).strip()
                        if content and not ephemeral_command:
                            await store.aadd_message(
                                user_id,
                                chat_id,
                                "notice",
                                content,
                                metadata={
                                    "header": event.get("node", ""),
                                    "kind": (data.get("details") or {}).get(
                                        "kind", "progress"
                                    ),
                                },
                            )
                    elif t == "state":
                        data = event.get("data") or {}
                        section_key = data.get("key") or event.get("node")
                        if section_key == TOOL_ROUND_SECTION_KEY:
                            tool_round = data
                    if t in _HYDRATION_EVENT_TYPES:
                        # Pane event: persisted so the inspector/status panes
                        # survive a reload (flushed in ``finally``).
                        pane_events.append(event)
                    yield f"data: {json.dumps(event)}\n\n"
        except EmptyInputError as e:
            logger.warning(
                "stream_response: resume requested but nothing to resume for "
                "thread=%s: %s",
                thread_id,
                e,
            )
            yield _error_frame(
                "Nothing to resume for this chat.",
                type(e).__name__,
                resumable=False,
            )
        except Exception as e:  # noqa: BLE001
            logger.error(f"{e}\n{traceback.format_exc()}")
            yield _error_frame(str(e), type(e).__name__, resumable=True)
        except (asyncio.CancelledError, GeneratorExit):
            # Stop or a client disconnect.  Re-raised so the run still ends.
            stopped = True
            raise
        finally:
            registry.clear(thread_id)
            # Stopping the run does not stop a tool already on the MCP server
            # (#254), so record each call that was still running with a note
            # to terminate it manually.
            entries = stopped_tool_entries(tool_round) if stopped else []
            if entries and not ephemeral_command:
                logger.info(
                    "stream_response(user_id=%s chat_id=%s): stopped with %d "
                    "tool call(s) running",
                    user_id,
                    chat_id,
                    len(entries),
                )
                rows = _tool_event_messages({"data": {"tools": entries}})
                try:
                    await store.aadd_messages(user_id, chat_id, rows)
                except Exception as e:  # noqa: BLE001
                    logger.warning("failed to persist stopped tool calls: %s", e)
            if pane_events:
                try:
                    await store.aadd_chat_events(user_id, chat_id, pane_events)
                except Exception as e:  # noqa: BLE001
                    logger.warning("failed to persist UI events: %s", e)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
