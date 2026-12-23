#!/usr/bin/env python3
"""
Shared MCP tools caller node.

See ``devdocs/system/streams.md`` (chat-renderable ``tool`` events) and
``devdocs/system/mcp-permissions.md``; ADRs 0020, 0034 and 0040.

File: klea_utils/nodes/tools_caller.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from collections.abc import Callable, Collection, Mapping
from typing import Any, Literal

from fastmcp.client.client import CallToolResult
from langgraph.types import interrupt
from mcp.types import (
    AudioContent,
    BlobResourceContents,
    EmbeddedResource,
    ImageContent,
    ResourceLink,
)
from pydantic import BaseModel

from klea_utils.client_context import ClientContext, client_context_from_context
from klea_utils.mcp.access import (
    DEFAULT_ACCESS_LEVEL,
    DEFAULT_PATH_CHECK_MODE,
    DEFAULT_PATH_CHECK_STANCE,
)
from klea_utils.mcp.dispatch import dispatch_tool_calls
from klea_utils.mcp.path_detect import PathRequest
from klea_utils.mcp.permission_hitl import (
    PermissionResolution,
    PermissionResponse,
    build_permission_payload,
    resolve_decisions,
)
from klea_utils.mcp.schemas import ToolInfo
from klea_utils.nodes.abstract import (
    AbstractLangGraphNode,
    NodeStreamData,
    NodeStreamEvent,
)
from klea_utils.nodes.base import _current_session_id
from klea_utils.nodes.context import ToolCallerContext
from klea_utils.stores.utils import (
    STORES_CONFIG_META_KEY,
    STORES_DISABLED_META_KEY,
)


def _plan_goal_line(goal_state: Any) -> str:
    """Return the one-line ``Goal: ...`` status-pane label, when available.

    The label and its bounding come from the goal schema's own
    ``GoalSchema.goal_label`` render method in ``klea_agent``, reached by duck
    typing only (this package must not import ``klea_agent``), so the label and
    its truncation rule stay identical across producers and frontends.

    :param goal_state: The state's goal object, or ``None``.
    :returns: ``"Goal: <bounded goal>"``, or ``""`` when there is none.
    """
    label = getattr(goal_state, "goal_label", None)
    if callable(label):
        return label()
    return ""


def _current_step(state: Any) -> int:
    """Return the 1-based plan step whose attempts ``retry_count`` counts.

    Mirrors the router's notion of the current step by duck typing only
    (this package must not import ``klea_agent``): the plan's
    ``current_step()`` number when it is a positive int, else the first
    positive ``step`` stamped on the batch's tool calls, else ``1``.

    :param state: Current graph state.
    :returns: The 1-based plan step number.
    """
    plan = getattr(state, "plan", None)
    if plan is not None:
        current = getattr(plan, "current_step", None)
        if callable(current):
            number = getattr(current(), "step_number", 0)
            if isinstance(number, int) and number > 0:
                return number
    for call in getattr(state, "tool_calls", None) or []:
        number = getattr(call, "step", None)
        if isinstance(number, int) and number > 0:
            return number
    return 1


def _retry_count(state: Any) -> int:
    """Return the 0-based retry count for the current plan step.

    ``tool_retry_counts`` holds a step's **previous consecutive failed**
    attempts (ADaPT; the counter is cleared as soon as the step makes
    progress), so the count is emitted as-is and a consumer that wants a
    1-based attempt number adds one.  A state without ``tool_retry_counts``
    has count ``0``.  HTTP/LLM transport retries never affect this number.

    :param state: Current graph state.
    :returns: The 0-based retry count for the current step.
    """
    counts = getattr(state, "tool_retry_counts", None) or {}
    try:
        return int(counts.get(_current_step(state), 0))
    except (TypeError, ValueError):
        return 0


def _grouped_tool_lines(records: list[str]) -> list[str]:
    """Collapse per-call records into one status line per tool.

    *records* holds one ``"<tool>\t<title>\t<outcome>"`` entry per dispatched
    call, in the order the calls ran; *outcome* is ``ok``/``failed`` for the
    end-of-round status section and ``running`` for the pre-dispatch one.
    Lines are keyed on the raw tool name (``title`` is only the displayed
    label, so two tools sharing a title never merge), keep first-seen order,
    count each tool's outcomes, and omit a zero count, so a round that called
    one tool five times successfully reads ``ok x5`` and a round that is about
    to run it three times reads ``running x3``.

    :param records: The per-call records collected from the round.
    :returns: One markdown bullet per tool, or an empty list when no call ran.
    """
    counts: dict[str, dict[str, int]] = {}
    titles: dict[str, str] = {}
    for record in records:
        name, _, rest = record.partition("\t")
        title, _, outcome = rest.partition("\t")
        per_tool = counts.setdefault(name, {})
        per_tool[outcome] = per_tool.get(outcome, 0) + 1
        titles.setdefault(name, title or name)
    known = ("ok", "failed", "running")
    lines: list[str] = []
    for name, outcomes in counts.items():
        ordered = [*known, *(o for o in outcomes if o not in known)]
        parts = [
            (outcome if outcome == "running" else f"{outcome} x{outcomes[outcome]}")
            for outcome in ordered
            if outcomes.get(outcome)
        ]
        lines.append(f"- **{titles[name]}**: {', '.join(parts)}")
    return lines


class ToolsCallerNode(
    AbstractLangGraphNode[BaseModel, dict[str, Any], ToolCallerContext]
):
    """Node that gates and dispatches the selected MCP tool calls.

    Shared by Klea Agent and Klea RAG.  Reads ``state.tool_calls`` (a list of
    ``ToolCallSchema``), gates each call client-side through
    :func:`klea_utils.mcp.dispatch.dispatch_tool_calls` (permission layer),
    emits info/debug stream events, and writes ``state.tool_results``.

    Applications that need extra post-dispatch state updates (e.g. the
    agent's per-plan-step status) pass a *post_dispatch* callback that
    receives the state, the results, and a per-result "displayed" flag, and
    returns additional state updates.
    """

    def __init__(
        self,
        logger: logging.Logger,
        label: str,
        mcp_client: Any | None,
        tool_infos: dict[str, ToolInfo] | None = None,
        post_dispatch: Callable[[Any, list[CallToolResult]], dict[str, Any]]
        | None = None,
        permission_policy: Literal["deny", "ask"] = "deny",
        mcp_session_pool: Any | None = None,
        step_summary_getter: Callable[[Any], Mapping[int, str]] | None = None,
    ):
        """Initialise the tools caller node.

        :param logger: Logger instance
        :param label: Human-readable label for UI progress display
        :param mcp_client: MCP client instance (None skips tool calls).
            Typed as ``Any`` for the same reason as
            :func:`klea_utils.mcp.dispatch.dispatch_tool_calls`: fastmcp's
            ``call_tool`` signature does not cleanly match a structural
            protocol, so tests substitute a fake.
        :param tool_infos: Mapping of tool name to its :class:`ToolInfo`, used
            for the client-side gates (``meta`` ``checkpaths`` and the
            ADR-0037 ``read_only``/``destructive`` capability).  Built by the
            orchestrator from ``BaseLangGraph.tools_info``.  ``None`` disables
            both gates.
        :param post_dispatch: Optional ``(state, results, displayed) -> state_updates``
            callback for application-specific updates after dispatch.  The
            state is passed untyped so app-specific state schemas fit, and
            ``displayed`` is a per-result flag (aligned with *results*) for
            results the node streamed a display event for.
        :param permission_policy: ``deny`` (default) rejects a call that
            touches a path outside the permitted roots; ``ask`` pauses the run
            for a per-path allow-now / allow-session / deny decision via the
            shared HITL interrupt (ADR-0007).  RAG keeps the default.
        :param mcp_session_pool: Optional per-session MCP client pool exposing
            ``get(session_id)``.  When given, each dispatch uses the client
            pooled for the current chat thread so concurrent chats do not
            share one MCP session; ``None`` (the default) keeps the shared
            client.
        :param step_summary_getter: Optional callable mapping the run's state
            to a ``{step_number: summary}`` mapping, used to label a detected
            path request with the plan step its call serves (display only;
            never a decision key).  ``None`` (the default) adds no step
            context, so a plan-less run's ask stays valid and step-free.

        The path-permission boundary is the per-session ``state.project_root``
        (falling back to the process working directory); the node holds no
        root of its own so a shared node instance cannot leak one session's
        root into another.
        """
        super().__init__(logger=logger, label=label)
        self._mcp_client = mcp_client
        self._tool_infos = tool_infos
        self._post_dispatch = post_dispatch
        self._permission_policy = permission_policy
        self._mcp_session_pool = mcp_session_pool
        self._step_summary_getter = step_summary_getter

    async def execute(self, state: BaseModel) -> dict[str, Any]:
        """Gate and dispatch the tool calls in ``state.tool_calls``.

        Skipped entirely -- no dispatch, no streaming, no state update -- when
        there is nothing to dispatch (no tool calls, or no MCP client).  An
        empty round is routed around upstream (the agent's picker router sends
        it to replan; RAG resets ``tool_results`` at graph entry), so a
        dispatched round always overwrites ``tool_results`` and no stale batch
        survives.

        :param state: Current graph state (must carry ``tool_calls``).
        :returns: ``{"tool_results": [...]}`` plus any callback extras.
        """
        # Per-run context (values local to the run, not on the shared node).
        ctx = ToolCallerContext(
            hitl_enabled=getattr(state, "hitl_enabled", True),
            path_check_mode=getattr(state, "path_check_mode", DEFAULT_PATH_CHECK_MODE),
            path_check_stance=getattr(
                state, "path_check_stance", DEFAULT_PATH_CHECK_STANCE
            ),
        )

        if not self._pre_exec(state, ctx):
            self.logger.debug("No tool calls to dispatch; skipping")
            return {}

        self._pre_exec_stream(ctx)
        tool_calls = getattr(state, "tool_calls", [])
        access_level = getattr(state, "access_level", DEFAULT_ACCESS_LEVEL)
        self.logger.debug(
            f"{tool_calls = }\n{access_level = }\n"
            f"tool_infos_configured = {self._tool_infos is not None}"
        )
        # Signal the round start in the status pane (coarse: every call is
        # marked ``running`` together); the end-of-round ``_get_status``
        # replaces the section with ``ok``/``error``.
        running = self._get_running_tools(state)
        if running:
            self.write_custom_stream(
                NodeStreamEvent(
                    type="state", node=self.label, data=running
                ).model_dump()
            )
        # Mark the batch's plan steps in their own pane entry (separate from
        # the running-tools entry above), render-only: the plan itself is not
        # written.  The hook owns the guard and returns ``None`` when the state
        # has no plan (shared RAG state), when the plan object cannot render,
        # or when the batch stamped no step numbers.
        plan_state = self._get_running_steps_state(state)
        if plan_state:
            self.write_custom_stream(
                NodeStreamEvent(
                    type="state", node=self.label, data=plan_state
                ).model_dump()
            )
        session_id = self._session_id_for_dispatch(state)
        client_context = self._client_context_for_dispatch()
        # Per-request metadata forwarded to the MCP server, kept out of the
        # tool arguments (``call.args`` stays exactly what the picker bound):
        # the stores-configuration path the client supplied for this request,
        # when any.  Absent, no ``meta`` keyword is passed at all, so the
        # server keeps using its own configured stores file.
        stores_config = (
            client_context.stores_config if client_context is not None else None
        )
        disabled_stores = (
            list(client_context.disabled_stores) if client_context is not None else []
        )
        meta: dict[str, str] = {}
        if stores_config:
            meta[STORES_CONFIG_META_KEY] = str(stores_config)
        if disabled_stores:
            # Lazy: only a run that leaves a store out encodes the JSON array.
            import json

            meta[STORES_DISABLED_META_KEY] = json.dumps(
                disabled_stores, separators=(",", ":")
            )
        meta_kwargs: dict[str, Any] = {"meta": meta} if meta else {}
        # The checkpointed project root wins; otherwise the client's cwd is
        # the effective root for this run.  The fallback is deliberately not
        # written back to state, so a TUI relaunched elsewhere is followed.
        project_root = getattr(state, "project_root", "") or None
        if project_root is None and client_context is not None:
            project_root = client_context.cwd
        allowed_dirs = [
            str(directory) for directory in (getattr(state, "allowed_dirs", []) or [])
        ]
        allowed_files = [
            str(path) for path in (getattr(state, "allowed_files", []) or [])
        ]
        resolver = (
            self._make_permission_resolver(ctx)
            if self._permission_policy == "ask"
            else None
        )
        # Plan-step context for the permission ask (display only): dispatch
        # stamps each detected request with the step the dispatching call
        # serves, which the resolver receives on the request objects and hoists
        # into the ask.  A plan-less run (e.g. Klea RAG) supplies no map, so its
        # requests stay valid and step-free.
        step_summaries = (
            self._step_summary_getter(state)
            if self._step_summary_getter is not None
            else None
        )
        results = await dispatch_tool_calls(
            self._mcp_client,
            tool_calls,
            self._tool_infos,
            project_root,
            access_level=access_level,
            allowed_dirs=allowed_dirs,
            allowed_files=allowed_files,
            permission_resolver=resolver,
            session_id=session_id,
            mcp_session_pool=self._mcp_session_pool,
            client_context=client_context,
            step_summaries=step_summaries,
            path_check_mode=ctx.path_check_mode,
            on_dispatch=lambda dispatched: self._stream_dispatched_tools(
                state, dispatched
            ),
            disabled_servers=list(getattr(state, "disabled_mcp_servers", []) or []),
            **meta_kwargs,
        )
        self.logger.debug(f"{results =}")
        ctx.tool_results = results

        self._post_exec_stream(state, ctx)

        updates: dict[str, Any] = {"tool_results": results}
        if ctx.allowed_session_dirs:
            merged = list(dict.fromkeys([*allowed_dirs, *ctx.allowed_session_dirs]))
            self.logger.info(
                f"Session directories approved\n{ctx.allowed_session_dirs = }"
            )
            updates["allowed_dirs"] = merged
        if ctx.allowed_session_files:
            merged_files = list(
                dict.fromkeys([*allowed_files, *ctx.allowed_session_files])
            )
            self.logger.info(f"Session files approved\n{ctx.allowed_session_files = }")
            updates["allowed_files"] = merged_files
        if self._post_dispatch:
            updates.update(self._post_dispatch(state, results))
        return updates

    def _session_id_for_dispatch(self, state: BaseModel) -> str | None:
        """Return the chat-thread id used to select a pooled MCP client.

        Uses the current LangGraph ``thread_id`` (the stable per-conversation
        session id) and falls back to a ``thread_id`` attribute on the state.
        ``None`` means "no per-session client", so the dispatcher keeps the
        shared MCP client.
        """
        session_id = _current_session_id()
        if session_id:
            return str(session_id)
        thread_id = getattr(state, "thread_id", None)
        return str(thread_id) if thread_id else None

    def _client_context_for_dispatch(self) -> ClientContext | None:
        """Return the run's client context, or ``None`` outside a graph run.

        The context is carried on the LangGraph runtime context (ADR-0033) and
        is only present when a frontend supplied one for this run.
        """
        try:
            from langgraph.runtime import get_runtime

            runtime_context = get_runtime().context
        except Exception:
            self.logger.debug("Could not read the runtime context", exc_info=True)
            return None
        return client_context_from_context(runtime_context)

    def _make_permission_resolver(
        self, ctx: ToolCallerContext
    ) -> Callable[[list[PathRequest]], PermissionResolution]:
        """Return a resolver that pauses the run for per-path user approval.

        Injected into :func:`dispatch_tool_calls`: it issues the shared HITL
        ``interrupt`` (ADR-0046), records session-approved directories on
        *ctx* (persisted by :meth:`execute`), and returns the resolution so
        dispatch can enforce it.
        """

        def resolver(requests: list[PathRequest]) -> PermissionResolution:
            self.logger.info(f"Requesting path permission\n{len(requests) = }")
            if not ctx.hitl_enabled:
                if ctx.path_check_stance == "allow":
                    resolution = PermissionResolution(
                        allowed_now=[request.approval_key for request in requests]
                    )
                else:
                    resolution = PermissionResolution(
                        denied=[request.approval_key for request in requests]
                    )
                self._emit_permission_inspect(requests, resolution)
                return resolution
            response = interrupt(
                build_permission_payload(requests),
                response_schema=PermissionResponse,
            )
            resolution = resolve_decisions(requests, response)
            kind_by_key = {request.approval_key: request.kind for request in requests}
            ctx.allowed_session_dirs = [
                key
                for key in resolution.allowed_session
                if kind_by_key.get(key) != "sensitive"
            ]
            ctx.allowed_session_files = [
                key
                for key in resolution.allowed_session
                if kind_by_key.get(key) == "sensitive"
            ]
            self.logger.debug(
                f"Permission resolved\n{resolution = }\n"
                f"{ctx.allowed_session_dirs = }\n{ctx.allowed_session_files = }"
            )
            self._emit_permission_inspect(requests, resolution)
            return resolution

        return resolver

    def _emit_permission_inspect(
        self, requests: list[PathRequest], resolution: PermissionResolution
    ) -> None:
        """Emit an ``inspect`` entry summarising a resolved permission ask.

        Gives the inspection pane a record of what was asked and decided
        (the chat form is transient), so the user can audit a path decision
        after the run continues.
        """
        allowed = len(resolution.allowed_now) + len(resolution.allowed_session)
        summary = f"Path permission: {allowed} allowed, {len(resolution.denied)} denied"
        if resolution.not_a_path:
            summary += f", {len(resolution.not_a_path)} not a path"
        details = {
            "requests": [
                {
                    "kind": request.kind,
                    "key": request.approval_key,
                    "confidence": request.confidence,
                    "source": request.source,
                    "tool": request.tool,
                    "argument": request.argument,
                    "path": request.path,
                    "directory": request.directory,
                    "path_display": request.path_display(),
                    "directory_display": request.directory_display(),
                    "path_length": len(request.path),
                    "directory_length": len(request.directory),
                    "raw_preview": request.raw_preview(),
                    "raw_length": len(request.raw),
                    "argument_preview": request.argument_preview,
                }
                for request in requests
            ],
            "resolution": resolution.model_dump(),
        }
        event = NodeStreamEvent(
            type="inspect",
            node=self.label,
            data=NodeStreamData(
                heading="Path permission", summary=summary, details=details
            ),
        )
        self.write_custom_stream(event.model_dump())

    def _pre_exec(self, state: BaseModel, ctx: ToolCallerContext) -> bool:
        """Run only when there are tool calls and a client to dispatch to."""
        return bool(getattr(state, "tool_calls", None)) and self._mcp_client is not None

    def _post_exec_stream(self, state: BaseModel, ctx: ToolCallerContext) -> None:
        """Emit the shared events, then any chat-renderable tool output."""
        super()._post_exec_stream(state, ctx)
        entries = self._compute_displays(state, ctx)
        if entries:
            self.write_custom_stream(
                {"type": "tool", "node": self.label, "data": {"tools": entries}}
            )

    def _compute_displays(
        self, state: BaseModel, ctx: ToolCallerContext
    ) -> list[dict[str, Any]]:
        """Return the display entries for the last round.

        The entries are the chat-renderable payloads (one per result at most).
        """
        tool_calls = getattr(state, "tool_calls", [])
        retry_count = _retry_count(state)
        entries: list[dict[str, Any]] = []
        for tc, result in zip(tool_calls, ctx.tool_results, strict=False):
            entry = self._display_entry_for(tc, result)
            if entry is None:
                continue
            entry["retry_count"] = retry_count
            entries.append(entry)
        return entries

    def _tool_display_entries(
        self, tool_calls: list[Any], results: list[CallToolResult]
    ) -> list[dict[str, Any]]:
        """Return chat-renderable per-tool entries for the last round.

        Each entry is ``{tool, title, header, mime, data, meta, display}``:
        ``mime`` is the single type vocabulary (mirroring MCP's ``mimeType``),
        ``data`` the payload (text or base64), ``meta`` extras (path, language,
        additions/deletions, uri, ...) and ``display`` a preformatted text
        fallback for clients that cannot render ``mime``.

        Sources, in order: typed MCP content blocks (``ImageContent`` /
        ``AudioContent`` / ``EmbeddedResource`` / ``ResourceLink`` - the
        standard, third-party-friendly path); then structured conventions
        (``diff`` -> ``text/x-diff``, ``code`` -> ``text/x-<language>``,
        ``display`` -> ``text/markdown``); then a self-describing
        ``display`` dict (``{"mime", "data", "meta"}``); then, for any
        result still without an entry, a bounded generic ``text/x-shell``
        entry (call line plus a bounded text projection) so a third-party
        tool that declares no display convention is never silently invisible.
        Plain ``TextContent`` is not surfaced as the primary payload (ours is
        the JSON dump).  A result with a tool name is therefore never skipped,
        errored or not: an errored result shows whatever it declared, else the
        bounded generic entry.
        """
        per_result = [
            self._display_entry_for(tc, result)
            for tc, result in zip(tool_calls, results, strict=False)
        ]
        return [entry for entry in per_result if entry is not None]

    def _display_entry_for(
        self, tc: Any, result: CallToolResult
    ) -> dict[str, Any] | None:
        """Build a display entry for one call/result, or ``None``.

        Precedence: a typed MCP content block first, then a structured
        display convention (``display``/``diff``/``code``).  Failing both,
        every result that carries a tool name gets a bounded generic
        ``text/x-shell`` entry: the call line plus a bounded text projection
        of the output, so no tool result is silently invisible in the chat
        (third-party tools are not required to follow the Klea convention).

        Errored results follow the same precedence, so a failed call shows
        whatever it declared and otherwise falls back to the bounded generic
        entry: a failed ``run_command`` is exactly what the user must see,
        and a failed read-only call is evidence the user should be able to
        read without opening the inspect pane.
        """
        info = self._tool_infos.get(tc.tool) if self._tool_infos else None
        title = info.title if info and info.title else tc.tool
        entry = self._display_from_content(result, tc.tool, title)
        if entry is None and isinstance(result.structured_content, dict):
            entry = self._display_from_structured(
                result.structured_content, tc.tool, title
            )
        if entry is None:
            entry = self._display_from_call(tc, result, title)
        if entry is not None:
            # Carried to the frontend so it can style an errored block.
            entry["is_error"] = bool(result.is_error)
        return entry

    #: Cap for the generic fallback's text projection.  Deliberately well below
    #: the tools' own output budget (``DEFAULT_MAX_OUTPUT_CHARS``) so a single
    #: huge result cannot flood the chat transcript.
    _FALLBACK_TEXT_MAX_CHARS = 800
    #: Appended when the generic fallback truncates a long output.
    _FALLBACK_TRUNCATION_MARKER = "[truncated]"

    def _display_from_call(
        self, tc: Any, result: CallToolResult, title: str
    ) -> dict[str, Any] | None:
        """Build the bounded generic entry for any tool result.

        The last-resort display for a result that provided no typed content
        block and no display convention (third-party MCP servers are not
        required to follow the Klea convention).  The entry keeps a
        ``text/x-shell`` call line ``tool(arg=...)`` with each argument value
        summarised, so the user can see what was invoked without a long
        argument dump, and appends a bounded plain-text projection of the
        result (see :meth:`_bounded_result_text`), truncated with an explicit
        marker.

        A result carrying a typed media/binary payload keeps its typed MIME
        (handled earlier by :meth:`_display_from_content`); if one reaches
        this fallback it shows the call line only, since base64 must never be
        dumped into the chat as text.  ``None`` is returned only when the call
        carries no tool name to label the entry with.
        """
        name = getattr(tc, "tool", "") or ""
        if not name:
            return None
        call = ToolsCallerNode._call_line(tc)
        text = (
            ""
            if ToolsCallerNode._has_binary_payload(result)
            else ToolsCallerNode._bounded_result_text(result)
        )
        data = f"{call}\n{text}" if text else call
        self.logger.debug(f"{name = }\n{result.is_error = }")
        return ToolsCallerNode._display_entry(name, title, "text/x-shell", data)

    @classmethod
    def _bounded_result_text(cls, result: CallToolResult) -> str:
        """Return a bounded text projection of one tool result.

        Text content blocks are concatenated; failing those, a non-empty
        ``structured_content`` is rendered compactly.  The projection is
        capped at :data:`_FALLBACK_TEXT_MAX_CHARS` and ends with an explicit
        truncation marker.
        """
        parts: list[str] = []
        for block in result.content or []:
            text = getattr(block, "text", None)
            if isinstance(text, str) and text.strip():
                parts.append(text.strip())
        if not parts:
            structured = result.structured_content
            if isinstance(structured, dict) and structured:
                parts.append(
                    ToolsCallerNode._summarise_arg(
                        structured, limit=cls._FALLBACK_TEXT_MAX_CHARS
                    )
                )
        text = "\n".join(parts).strip()
        if len(text) > cls._FALLBACK_TEXT_MAX_CHARS:
            text = (
                text[: cls._FALLBACK_TEXT_MAX_CHARS].rstrip()
                + "\n"
                + cls._FALLBACK_TRUNCATION_MARKER
            )
        return text

    @staticmethod
    def _has_binary_payload(result: CallToolResult) -> bool:
        """Return whether the result carries a typed media/binary payload."""
        for block in result.content or []:
            if isinstance(block, (ImageContent, AudioContent)):
                return True
            if isinstance(block, BlobResourceContents):
                return True
            if isinstance(block, EmbeddedResource) and isinstance(
                block.resource, BlobResourceContents
            ):
                return True
        structured = result.structured_content
        return isinstance(structured, dict) and bool(structured.get("binary"))

    @staticmethod
    def _call_line(tc: Any) -> str:
        """Return the one-line ``tool(arg=...)`` rendering of a call.

        Each argument value is shortened with :meth:`_summarise_arg`, so a
        long argument does not flood the chat.
        """
        name = getattr(tc, "tool", "") or ""
        args = getattr(tc, "args", None) or {}
        rendered = ", ".join(
            f"{key}={ToolsCallerNode._summarise_arg(value)}"
            for key, value in args.items()
        )
        return f"{name}({rendered})"

    @staticmethod
    def _summarise_arg(value: Any, limit: int = 80) -> str:
        """Return a short single-line rendering of one argument value."""
        if isinstance(value, str):
            text = value.replace("\n", "\\n")
            if len(text) > limit:
                text = text[:limit] + "..."
            return f'"{text}"'
        text = repr(value).replace("\n", "\\n")
        if len(text) > limit:
            text = text[:limit] + "..."
        return text

    def _display_from_content(
        self, result: CallToolResult, tool: str, title: str
    ) -> dict[str, Any] | None:
        """Build an entry from a typed MCP content block, if any."""
        for block in result.content or []:
            if isinstance(block, (ImageContent, AudioContent)):
                return self._display_entry(
                    tool, title, block.mime_type, block.data, {"binary": True}
                )
            if isinstance(block, EmbeddedResource):
                resource = block.resource
                mime = resource.mime_type
                if not mime:
                    continue
                meta: dict[str, Any] = {"uri": str(resource.uri)}
                if isinstance(resource, BlobResourceContents):
                    meta["binary"] = True
                    return self._display_entry(tool, title, mime, resource.blob, meta)
                return self._display_entry(tool, title, mime, resource.text, meta)
            if isinstance(block, ResourceLink) and block.mime_type:
                return self._display_entry(
                    tool, title, block.mime_type, "", {"uri": str(block.uri)}
                )
        return None

    def _display_from_structured(
        self, structured: dict[str, Any], tool: str, title: str
    ) -> dict[str, Any] | None:
        """Build an entry from a structured result's display convention."""
        declared = structured.get("display")
        if isinstance(declared, dict):
            # Self-describing hook for tools: {"mime", "data", "meta"}.
            return self._display_entry(
                tool,
                title,
                declared.get("mime", "text/markdown"),
                declared.get("data", ""),
                declared.get("meta", {}),
            )
        if structured.get("diff"):
            path = structured.get("path", tool)
            adds = structured.get("additions", 0)
            dels = structured.get("deletions", 0)
            return self._display_entry(
                tool,
                title,
                "text/x-diff",
                structured["diff"],
                {"path": path, "additions": adds, "deletions": dels},
                header=f"{title}: {path} (+{adds}/-{dels})",
            )
        if structured.get("code"):
            language = structured.get("language", "")
            mime = f"text/x-{language}" if language else "text/plain"
            return self._display_entry(
                tool, title, mime, structured["code"], {"language": language}
            )
        if isinstance(declared, str) and declared.strip():
            return self._display_entry(tool, title, "text/markdown", declared)
        return None

    @staticmethod
    def _display_entry(
        tool: str,
        title: str,
        mime: str,
        data: Any,
        meta: dict[str, Any] | None = None,
        header: str | None = None,
    ) -> dict[str, Any]:
        """Assemble one display entry, including the text fallback."""
        return {
            "tool": tool,
            "title": title,
            "header": header if header is not None else title,
            "mime": mime,
            "data": data,
            "meta": meta or {},
            "display": ToolsCallerNode._fallback_display(mime, data),
        }

    @staticmethod
    def _fallback_display(mime: str, data: Any) -> str:
        """Return a client-agnostic text rendering of a display entry."""
        text = "" if data is None else str(data)
        if mime in ("text/x-diff", "text/x-patch"):
            return f"```diff\n{text}\n```"
        if mime.startswith(("image/", "audio/")):
            return f"[{mime} data, {len(text)} bytes]" if text else f"[{mime}]"
        if mime == "text/markdown":
            return text
        if mime.startswith("text/x-"):
            language = mime.split("/", 1)[1][2:]
            return f"```{language}\n{text}\n```"
        return text

    def _get_inspect(self, state: BaseModel, ctx: ToolCallerContext) -> NodeStreamData:
        """Return the inspection payload for the completed dispatch.

        The inspection pane shows the dispatch summary plus the full tool
        calls (arguments and reasons) and their results.  The status pane gets
        a compact ``ok``/``error`` view from ``_get_status``; renderable
        outputs (e.g. diffs) surface in the chat.
        """
        tool_calls = getattr(state, "tool_calls", []) or []
        tool_names = [tc.tool for tc in tool_calls]
        success_count = sum(1 for r in ctx.tool_results if not r.is_error)
        return NodeStreamData(
            heading="Tool Execution",
            summary=f"Called {len(tool_names)} tool(s), {success_count} succeeded",
            details={
                "retry_count": _retry_count(state),
                "tool_names": tool_names,
                "total_calls": len(tool_names),
                "successful_calls": success_count,
                "failed_calls": len(tool_names) - success_count,
                "tool_calls": [
                    {"tool": tc.tool, "arguments": tc.args, "reason": tc.reason}
                    for tc in tool_calls
                ],
                "tool_results": [
                    {
                        "tool": tool_names[i] if i < len(tool_names) else f"tool_{i}",
                        "is_error": r.is_error,
                        "content": str(r.content) if r.content else None,
                        "structured_content": r.structured_content,
                    }
                    for i, r in enumerate(ctx.tool_results)
                ],
            },
        )

    def _get_running_steps_state(self, state: BaseModel) -> NodeStreamData | None:
        """Return the plan section marking the batch's steps as current.

        Builds the ``key="plan"`` status-pane entry for a dispatch round from
        the distinct step numbers stamped on the batch's calls.  The plan
        render is added only when the batch stamped step numbers and the state
        carries a plan (the shared RAG state does not), so a plan-less run
        emits exactly the previous entries.  ``current_numbers`` marks every
        pending step in the batch, which is what parallel work needs; the
        structured content blocks stay with the agent-side emitters
        (``klea_agent.nodes.plan_content`` is a higher package and must not be
        imported here), leaving the preformatted ``display`` fallback.  A
        subclass may override this hook to attach them.

        :returns: The plan status section, or ``None`` when the state carries
            no plan to mark or the batch stamped no step numbers.
        """
        tool_calls = getattr(state, "tool_calls", []) or []
        dispatched = sorted(
            {
                step
                for step in (getattr(call, "step", None) for call in tool_calls)
                if isinstance(step, int) and step > 0
            }
        )
        plan = getattr(state, "plan", None)
        if plan is None or not hasattr(plan, "render") or not dispatched:
            return None
        goal_state = getattr(state, "goal", None)
        goal = _plan_goal_line(goal_state)
        display = plan.render(markdown=True, current_numbers=set(dispatched))
        if goal:
            display = f"{goal}\n\n{display}"
        self.logger.debug(f"{dispatched = }\n{goal = }")
        return NodeStreamData(
            heading=plan.status_heading(goal=getattr(goal_state, "goal", "") or ""),
            summary=f"{len(plan.step_list)} step(s); status={plan.status}",
            display=display,
            key="plan",
            preformatted=True,
            details={"retry_count": _retry_count(state)},
        )

    def _stream_dispatched_tools(
        self, state: BaseModel, dispatched: Collection[int]
    ) -> None:
        """Re-emit the running section once the gates have passed.

        Called by :func:`dispatch_tool_calls` just before the admitted calls
        go to the server, so ``details["running_calls"]`` names only calls
        that really reached it.  A call denied by a gate, or one waiting on a
        permission ask, is never reported as still running on Stop.
        """
        running = self._get_running_tools(state, dispatched)
        if running:
            self.write_custom_stream(
                NodeStreamEvent(
                    type="state", node=self.label, data=running
                ).model_dump()
            )

    def _get_running_tools(
        self, state: BaseModel, dispatched: Collection[int] = ()
    ) -> NodeStreamData | None:
        """Return the status-pane section for a round that is about to run.

        Emitted before dispatch so the status pane shows each tool as
        ``running``; the end-of-round :meth:`_get_status` replaces the same
        section with ``ok``/``error``.  Coarse by design: every dispatched
        call is marked running together, so a same-resource call that is
        serialised (ADR-0041) or a gated call will read ``running`` until the
        round ends.  Calls with no usable name are skipped, matching
        :meth:`_get_status`.

        ``details["running_calls"]`` lists each call in *dispatched* (tool,
        title and the ``tool(arg=...)`` call line), so a run stopped mid-round
        can still show which calls were in flight (see
        :func:`klea_utils.ui.stream_events.stopped_tool_entries`).  It is empty
        until the gates have passed: the section emitted before dispatch has
        none, and :meth:`_stream_dispatched_tools` re-emits it with the calls
        that were actually sent.

        :param dispatched: Indices into ``state.tool_calls`` of the calls sent
            to the server.
        :returns: A status section, or ``None`` when there is nothing to run.
        """
        tool_calls = getattr(state, "tool_calls", []) or []
        records: list[str] = []
        running_calls: list[dict[str, str]] = []
        sent = set(dispatched)
        for i, tc in enumerate(tool_calls):
            if not tc.tool.strip():
                continue
            info = self._tool_infos.get(tc.tool) if self._tool_infos else None
            title = info.title if info and info.title else tc.tool
            records.append(f"{tc.tool}\t{title}\trunning")
            if i in sent:
                running_calls.append(
                    {"tool": tc.tool, "title": title, "call": self._call_line(tc)}
                )
        # One line per tool, not per call: a round that calls the same tool
        # several times stays compact in the status pane.
        lines = _grouped_tool_lines(records)
        if not lines:
            return None
        return NodeStreamData(
            heading="Tool Execution",
            key=self.label,
            summary=f"Running {len(tool_calls)} tool(s)",
            display="\n".join(lines),
            details={
                "retry_count": _retry_count(state),
                "running_calls": running_calls,
            },
        )

    def _get_status(
        self, state: BaseModel, ctx: ToolCallerContext
    ) -> NodeStreamData | None:
        """Return per-tool execution status for the status pane.

        The status pane shows ground truth -- which tools actually ran and
        whether each succeeded -- as a generic ``ok``/``error`` label per tool
        (frontends may map the labels to icons).  The selected args, the
        picker's reasons and the full results stay in the inspection pane
        (``_get_inspect``), and renderable outputs (e.g. diffs) surface in the
        chat.  Returns ``None`` for a round with no calls so empty rounds
        leave the pane unchanged.

        :returns: A status section, or ``None`` when nothing was called.
        """
        tool_calls = getattr(state, "tool_calls", []) or []
        # Skip calls with no usable name: rendering the empty title would show
        # a meaningless "****: error".  Their failure is still visible in the
        # inspection pane and drives Triage.
        lines: list[str] = []
        for tc, result in zip(tool_calls, ctx.tool_results, strict=False):
            if not tc.tool.strip():
                continue
            info = self._tool_infos.get(tc.tool) if self._tool_infos else None
            title = info.title if info and info.title else tc.tool
            outcome = "failed" if result.is_error else "ok"
            lines.append(f"{tc.tool}\t{title}\t{outcome}")
        # One line per tool, not per call: a round that calls the same tool
        # several times stays compact in the status pane.
        lines = _grouped_tool_lines(lines)
        if not lines:
            return None
        return NodeStreamData(
            heading="Tool Execution",
            key=self.label,
            summary=f"Called {len(tool_calls)} tool(s)",
            display="\n".join(lines),
            details={"retry_count": _retry_count(state)},
        )
