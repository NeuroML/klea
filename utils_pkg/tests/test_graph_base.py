#!/usr/bin/env python3
"""
Test BaseLangGraph execution methods with a toy graph.

File: tests/test_graph_base.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast, override
from unittest import mock

import pytest
from fastmcp.mcp_config import MCPConfig
from klea_utils.graph.base import BaseLangGraph
from klea_utils.graph.context import KleaRunContext
from klea_utils.llm import LLMModel, create_configurable_model
from klea_utils.mcp.access import ToolAccessOverride
from klea_utils.nodes.answer_general import AnswerGeneral
from klea_utils.nodes.base import BaseLLMNode
from klea_utils.nodes.context import LLMNodeContext
from klea_utils.nodes.fixed_answer import FixedAnswer
from langchain_core.messages import AIMessage, AnyMessage
from langchain_core.prompt_values import StringPromptValue
from langchain_core.runnables import RunnableConfig
from mcp.types import Tool, ToolAnnotations
from pydantic import BaseModel, Field


class ToyState(BaseModel):
    """Minimal state for the toy graph."""

    query: str = ""
    message_for_user: str = ""
    messages: list[AnyMessage] = Field(default_factory=list)
    context_summary: str = ""


class ToyGraph(BaseLangGraph):
    """Minimal graph: AnswerGeneral (LLM) -> FixedAnswer (non-LLM) -> END."""

    env_class: type[BaseModel] = BaseModel
    config_class: type[BaseModel] = BaseModel
    env_var: str = "TOY_ENV_FILE"
    env_file_default: str = "toy.env"
    graph_name: str = "ToyGraph"

    def __init__(self):
        super().__init__(logging_level=logging.INFO, checkpoint="none", log_file=False)
        from platformdirs import PlatformDirs

        self.paths = PlatformDirs(self.graph_name.lower())
        self.logger = logging.getLogger(self.graph_name)

    @override
    def _load_env(self) -> None:
        """No-op: skip env file loading, provide minimal app_env/app_config.

        ``setup()`` calls ``_apply_model_names`` and
        ``_apply_provider_defaults`` after ``_load_env``, so the no-op must
        still provide the objects those helpers read from.
        """
        from types import SimpleNamespace
        from typing import cast

        from pydantic import BaseModel

        # ``app_env`` is typed ``BaseModel`` on the base class; the generated
        # settings instance is not available since ``_load_env`` is a no-op.
        self.app_env = cast(BaseModel, SimpleNamespace(chat_model="ollama:qwen3:0.6b"))
        self.app_config = cast(BaseModel, SimpleNamespace(providers={}))

    @override
    def _configure_resources(self) -> None:
        pass

    @override
    def _setup_models(self) -> None:
        model = create_configurable_model(logger=self.logger)
        self.llm_models = {
            "chat": LLMModel(
                instance=model,
                model_name="ollama:qwen3:0.6b",
            ),
        }

    @override
    async def _create_graph(self) -> None:
        from langgraph.graph import END, START, StateGraph

        workflow = StateGraph(ToyState)  # ty: ignore[invalid-assignment]

        self._answer_node = AnswerGeneral(
            logger=self.logger,
            label="Saying hello",
            llm_models=self.llm_models,
            memory=False,
        )
        workflow.add_node(self._answer_node.label, self._answer_node.execute)
        # The toy graph streams the free-text answer node's tokens.
        self.token_stream_nodes.add(self._answer_node.label)

        self._fixed_node = FixedAnswer(
            logger=self.logger,
            label="Fixed answer",
            state_attr="message_for_user",
            message="This is the fixed answer.",
        )
        workflow.add_node(self._fixed_node.label, self._fixed_node.execute)

        workflow.add_edge(START, self._answer_node.label)
        workflow.add_edge(self._answer_node.label, self._fixed_node.label)
        workflow.add_edge(self._fixed_node.label, END)

        self.graph = workflow.compile()


class TestBuildToolsInfoAnnotations:
    """_build_tools_info propagates MCP annotations onto ToolInfo (ADR-0037)."""

    @staticmethod
    def _tool(
        name: str,
        *,
        read_only: bool | None = None,
        destructive: bool | None = None,
        input_schema: dict | None = None,
    ) -> Tool:
        annotations = None
        if read_only is not None or destructive is not None:
            annotations = ToolAnnotations(
                read_only_hint=read_only, destructive_hint=destructive
            )
        return Tool(
            name=name,
            description=f"{name} tool",
            input_schema=input_schema or {},
            annotations=annotations,
        )

    def test_annotation_propagation(self):
        graph = ToyGraph()
        graph.mcp_tools = [
            self._tool("search", read_only=True),
            self._tool("delete", destructive=True),
            self._tool("plain"),
        ]
        graph.domain_mcp_configs = {
            "code": MCPConfig(mcpServers={"srv": {"url": "http://example.invalid/mcp"}})
        }

        graph._build_tools_info()

        info = graph.tools_info["code"]
        assert info["search"].read_only is True
        assert info["search"].destructive is None
        assert info["delete"].destructive is True
        assert info["delete"].read_only is None
        # An unannotated tool carries no capability signal.
        assert info["plain"].read_only is None
        assert info["plain"].destructive is None

    def test_single_server_tools_carry_the_server(self):
        """With one server every tool belongs to it (issue 226)."""
        graph = ToyGraph()
        graph.mcp_tools = [self._tool("search"), self._tool("plain")]
        graph.domain_mcp_configs = {
            "code": MCPConfig(mcpServers={"srv": {"url": "http://example.invalid/mcp"}})
        }

        graph._build_tools_info()

        info = graph.tools_info["code"]
        assert info["search"].server == "srv"
        assert info["plain"].server == "srv"

    def test_multi_server_tools_carry_their_prefix_server(self):
        """With several servers the name prefix gives the server."""
        graph = ToyGraph()
        graph.mcp_tools = [
            self._tool("bundled_read_file"),
            self._tool("nml_list_models"),
            self._tool("orphan"),
        ]
        graph.domain_mcp_configs = {
            "code": MCPConfig(
                mcpServers={
                    "bundled": {"url": "http://example.invalid/a"},
                    "nml": {"url": "http://example.invalid/b"},
                }
            )
        }

        graph._build_tools_info()

        info = graph.tools_info["code"]
        assert info["bundled_read_file"].server == "bundled"
        assert info["nml_list_models"].server == "nml"
        # A tool matching no server prefix is still skipped.
        assert "orphan" not in info

    def test_input_schema_propagation(self):
        """The tool's inputSchema is carried onto ToolInfo for the picker."""
        graph = ToyGraph()
        schema = {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }
        graph.mcp_tools = [self._tool("read", input_schema=schema)]
        graph.domain_mcp_configs = {
            "code": MCPConfig(mcpServers={"srv": {"url": "http://example.invalid/mcp"}})
        }

        graph._build_tools_info()

        assert graph.tools_info["code"]["read"].input_schema == schema

    def test_tools_by_name_flattened(self):
        graph = ToyGraph()
        graph.mcp_tools = [
            self._tool("search", read_only=True),
            self._tool("delete", destructive=True),
            self._tool("plain"),
        ]
        graph.domain_mcp_configs = {
            "code": MCPConfig(mcpServers={"srv": {"url": "http://example.invalid/mcp"}})
        }
        graph._build_tools_info()

        tools = graph._tools_by_name()

        assert tools["search"].read_only is True
        assert tools["delete"].destructive is True
        assert tools["plain"].read_only is None
        assert tools["plain"].destructive is None

    def _graph_with_overrides(self, tools, tool_access):
        graph = ToyGraph()
        graph.mcp_tools = tools
        graph.domain_mcp_configs = {
            "code": MCPConfig(mcpServers={"srv": {"url": "http://example.invalid/mcp"}})
        }
        graph.app_config = cast(
            BaseModel,
            SimpleNamespace(
                general=SimpleNamespace(access_level="full", tool_access=tool_access)
            ),
        )
        graph._build_tools_info()
        return graph

    def test_tool_access_override_relaxes_unannotated(self):
        """A config override can declare an unannotated tool read-only."""
        graph = self._graph_with_overrides(
            [self._tool("plain")],
            {"plain": ToolAccessOverride(read_only=True)},
        )
        assert graph.tools_info["code"]["plain"].read_only is True

    def test_tool_access_override_restricts_optimistic_tool(self):
        """A config override can mark an over-optimistic tool destructive."""
        graph = self._graph_with_overrides(
            [self._tool("search", read_only=True)],
            {"search": ToolAccessOverride(destructive=True)},
        )
        assert graph.tools_info["code"]["search"].destructive is True


class TestConfiguredAccessLevel:
    """The config default seeds state unless the request overrides (ADR-0037)."""

    def test_no_config_level_returns_none(self):
        # ToyGraph's app_config has no general.access_level.
        assert ToyGraph()._configured_access_level() is None

    def test_config_level_resolved(self):
        graph = ToyGraph()
        graph.app_config = cast(
            BaseModel,
            SimpleNamespace(general=SimpleNamespace(access_level="read_only")),
        )
        assert graph._configured_access_level() == "read_only"

    def test_seeds_default_when_request_omits(self):
        graph = ToyGraph()
        graph.app_config = cast(
            BaseModel,
            SimpleNamespace(general=SimpleNamespace(access_level="read_only")),
        )
        input_state: dict = {"query": "q"}

        graph._apply_access_level_default(input_state, None)

        assert input_state["access_level"] == "read_only"

    def test_request_overrides_config(self):
        graph = ToyGraph()
        graph.app_config = cast(
            BaseModel,
            SimpleNamespace(general=SimpleNamespace(access_level="read_only")),
        )
        input_state: dict = {"query": "q"}

        graph._apply_access_level_default(input_state, {"access_level": "full"})

        assert "access_level" not in input_state


class WarningGraph(ToyGraph):
    """ToyGraph with required model roles and empty model names.

    ``_setup_models`` declares the model roles with their ``required``
    flags, matching how real graphs declare ``llm_models``.
    """

    env_prefix = "TOY_"

    def _setup_models(self):
        model = create_configurable_model(logger=self.logger)
        self.llm_models = {
            "chat": LLMModel(instance=model, model_name="", required=True),
            "plan": LLMModel(instance=model, model_name="", required=True),
            "guard": LLMModel(instance=model, model_name="", required=False),
        }


class TestCheckRequiredModels:
    """Tests for the startup missing-model warning."""

    def test_warns_for_missing_models(self, caplog):
        graph = WarningGraph()
        graph._setup_models()

        with caplog.at_level(logging.WARNING, logger=graph.graph_name):
            graph._check_required_models()

        assert "have not been set: chat, plan" in caplog.text
        assert "have not been set: chat, plan, guard" not in caplog.text
        assert "TOY_CHAT_MODEL=<not set>" in caplog.text
        assert "TOY_PLAN_MODEL=<not set>" in caplog.text
        # Optional roles still appear in the current-state listing.
        assert "TOY_GUARD_MODEL=<not set>" in caplog.text

    def test_no_warning_when_required_models_set(self, caplog):
        graph = WarningGraph()
        graph._setup_models()
        instance = graph.llm_models["chat"].instance
        graph.llm_models["chat"] = LLMModel(
            instance=instance, model_name="ollama:qwen3:0.6b", required=True
        )
        graph.llm_models["plan"] = LLMModel(
            instance=instance, model_name="ollama:qwen3:0.6b", required=True
        )
        # guard stays empty but is optional -- must not trigger a warning.

        with caplog.at_level(logging.WARNING, logger=graph.graph_name):
            graph._check_required_models()

        assert "have not been set" not in caplog.text


class TestGraphLoggingLevel:
    """BaseLangGraph resolves its console logging level from env/flag > arg."""

    def _make_bare_graph(self):
        """A minimal BaseLangGraph subclass that skips heavy setup."""
        from types import SimpleNamespace

        class BareGraph(BaseLangGraph):
            env_class: type[BaseModel] = BaseModel
            config_class: type[BaseModel] = BaseModel
            env_var: str = "BARE_ENV_FILE"
            env_file_default: str = "bare.env"
            graph_name: str = "BareGraph"
            paths = SimpleNamespace(user_data_dir="/tmp/bare")

            def _configure_resources(self):
                pass

            def _setup_models(self):
                pass

            async def _create_graph(self):
                pass

        return BareGraph(log_file=False, checkpoint="none")

    def test_default_level_is_info(self, monkeypatch):
        """Without KLEA_LOG_LEVEL the default constructor level is INFO."""
        seen = {}

        def fake_setup(app_name, stderr_level=logging.INFO, **kwargs):
            seen["level"] = stderr_level

        monkeypatch.setattr("klea_utils.plogging.setup_root_logger", fake_setup)
        monkeypatch.delenv("KLEA_LOG_LEVEL", raising=False)
        self._make_bare_graph()
        assert seen.get("level") == logging.INFO

    def test_env_debug_overrides_constructor_level(self, monkeypatch):
        """KLEA_LOG_LEVEL=debug forces DEBUG regardless of the passed level."""
        seen = {}

        def fake_setup(app_name, stderr_level=logging.INFO, **kwargs):
            seen["level"] = stderr_level

        monkeypatch.setattr("klea_utils.plogging.setup_root_logger", fake_setup)
        monkeypatch.setenv("KLEA_LOG_LEVEL", "debug")
        self._make_bare_graph()
        assert seen.get("level") == logging.DEBUG

    def test_explicit_constructor_level_wins_when_env_unset(self, monkeypatch):
        """Without KLEA_LOG_LEVEL, an explicit logging_level is honored."""
        seen = {}

        def fake_setup(app_name, stderr_level=logging.INFO, **kwargs):
            seen["level"] = stderr_level

        monkeypatch.setattr("klea_utils.plogging.setup_root_logger", fake_setup)
        monkeypatch.delenv("KLEA_LOG_LEVEL", raising=False)
        from types import SimpleNamespace

        class WarningGraph(BaseLangGraph):
            env_class: type[BaseModel] = BaseModel
            config_class: type[BaseModel] = BaseModel
            env_var: str = "WARN_ENV_FILE"
            env_file_default: str = "warn.env"
            graph_name: str = "WarningGraph"
            paths = SimpleNamespace(user_data_dir="/tmp/warn")

            def _configure_resources(self):
                pass

            def _setup_models(self):
                pass

            async def _create_graph(self):
                pass

        WarningGraph(logging_level=logging.WARNING, log_file=False, checkpoint="none")
        assert seen.get("level") == logging.WARNING


class TestGraphBase:
    """Test all BaseLangGraph execution methods."""

    def setup_method(self):
        self.logger = logging.getLogger("test_graph_base")

    async def _make_graph(self):
        """Build a ToyGraph, skipping if ollama is unavailable."""
        try:
            graph = ToyGraph()
            await graph.setup()
            self.logger.info("ToyGraph setup complete")
            return graph
        except (ConnectionError, AssertionError) as e:
            self.logger.warning(f"Ollama unavailable, skipping: {e}")
            pytest.skip(str(e))

    @pytest.mark.localonly
    async def test_run_graph_invoke(self):
        """Test basic invoke returns a string."""
        toy_graph = await self._make_graph()
        self.logger.info("Testing run_graph_invoke")
        query = "Say 'hi' for testing."
        self.logger.info(f"{query = }")

        result = await toy_graph.run_graph_invoke(query)
        self.logger.info(f"Got result: {result!r}")

        assert isinstance(result, str)
        assert len(result) > 0
        assert result == "This is the fixed answer."
        self.logger.info("run_graph_invoke test passed")

    @pytest.mark.localonly
    async def test_run_graph_invoke_state(self):
        """Test invoke with full state dict."""
        toy_graph = await self._make_graph()
        self.logger.info("Testing run_graph_invoke_state")

        state = {"query": "Say 'hi' for testing."}
        self.logger.info(f"Initial {state = }")

        result = await toy_graph.run_graph_invoke_state(state)
        self.logger.info(f"Final state keys: {list(result.keys())}")
        self.logger.info(f"Final {result = }")

        assert isinstance(result, dict)
        assert "message_for_user" in result
        assert result["message_for_user"] == "This is the fixed answer."
        self.logger.info("run_graph_invoke_state test passed")

    @pytest.mark.localonly
    async def test_run_graph_stream(self):
        """Test astream yields message_for_user strings."""
        toy_graph = await self._make_graph()
        self.logger.info("Testing run_graph_stream")

        messages = []
        async for msg in toy_graph.run_graph_stream("Say 'hi' for testing."):
            self.logger.info(f"Streamed message: {msg!r}")
            messages.append(msg)

        self.logger.info(f"Got {len(messages)} streamed messages")

        assert len(messages) >= 1
        assert "This is the fixed answer." in messages
        self.logger.info("run_graph_stream test passed")

    @pytest.mark.localonly
    async def test_run_graph_astream_events(self):
        """Test astream_events v3 yields progress, token, and complete events.

        Event flow for the toy graph (AnswerGeneral -> FixedAnswer):

          1. AnswerGeneral (LLM node) calls ``write_custom_stream()`` at
             the top of ``execute()``, emitting a progress event via the
             ``custom`` channel.

          2. Token chunks from AnswerGeneral are yielded as ``type="token"``
             events (from the ``messages`` channel).

          3. FixedAnswer (non-LLM node) also calls ``write_custom_stream()``,
             emitting another progress event via the ``custom`` channel.

          4. After the graph completes, the final state is read from the
             ``values`` channel and yielded as ``type="complete"``.
             ``values`` channel and yielded as ``type="complete"``.
        """
        toy_graph = await self._make_graph()
        self.logger.info("Testing run_graph_astream_events")

        events = []
        async for event in toy_graph.run_graph_astream_events("Say 'hi' for testing."):
            self.logger.info(f"Event: {event}")
            events.append(event)

        self.logger.info(f"Got {len(events)} total events")

        progress_events = [e for e in events if e.get("type") == "progress"]
        token_events = [e for e in events if e.get("type") == "token"]
        complete_events = [e for e in events if e.get("type") == "complete"]

        self.logger.info(
            f"Event breakdown: "
            f"{len(progress_events)} progress, "
            f"{len(token_events)} token, "
            f"{len(complete_events)} complete"
        )

        self.logger.info(f"{progress_events = }")
        self.logger.info(f"{token_events = }")
        self.logger.info(f"{complete_events = }")

        assert len(events) >= 2

        progress_nodes = [e["node"] for e in progress_events]
        self.logger.info(f"Progress nodes: {progress_nodes}")

        # Both nodes appear via the custom channel (write_custom_stream).
        # "Saying hello" is emitted by AbstractLLMNode.execute() in its
        # template method; "Fixed answer" is emitted in its own execute().
        # Every node with a label now emits via the custom channel, so the
        # messages channel is only used for token content.
        assert "Saying hello" in progress_nodes
        assert "Fixed answer" in progress_nodes

        assert len(complete_events) == 1
        self.logger.info(f"Complete event: {complete_events[0]}")
        assert complete_events[0]["message_for_user"] == "This is the fixed answer."

        for te in token_events:
            assert "content" in te
            assert "node" in te
            assert isinstance(te["content"], str)

        self.logger.info("run_graph_astream_events test passed")


class ContextToyState(BaseModel):
    """Minimal state for the context-event forwarding graph."""

    query: str = ""
    message_for_user: str = ""
    mode: str = ""
    assurance: str = ""


class ContextGraph(BaseLangGraph):
    """Graph whose context event is *derived from state* (ADR-0032).

    ``context_snapshot`` projects state into a ``context`` event; one node
    writes the state fields and another tries to author a ``custom``
    ``context`` event -- the latter must NOT be forwarded, proving the
    separation is structural.
    """

    env_class: type[BaseModel] = BaseModel
    config_class: type[BaseModel] = BaseModel
    env_var: str = "CTX_ENV_FILE"
    env_file_default: str = "ctx.env"
    graph_name: str = "ContextGraph"

    def __init__(self):
        super().__init__(logging_level=logging.INFO, checkpoint="none", log_file=False)
        from platformdirs import PlatformDirs

        self.paths = PlatformDirs(self.graph_name.lower())
        self.logger = logging.getLogger(self.graph_name)

    @override
    def _load_env(self) -> None:
        from types import SimpleNamespace
        from typing import cast

        self.app_env = cast(BaseModel, SimpleNamespace(chat_model="dummy"))
        self.app_config = cast(BaseModel, SimpleNamespace(providers={}))

    @override
    def _configure_resources(self) -> None:
        pass

    @override
    def _setup_models(self) -> None:
        self.llm_models = {}

    @override
    def context_snapshot(self, state: dict[str, Any]) -> dict[str, Any] | None:
        """Project the state fields into the session context."""
        if not state.get("mode"):
            return None
        return {"mode": state.get("mode"), "assurance": state.get("assurance")}

    @override
    async def _create_graph(self) -> None:
        from langgraph.config import get_stream_writer
        from langgraph.graph import END, START, StateGraph

        workflow = StateGraph(ContextToyState)

        async def _set_mode(state):
            # Normal node behaviour: write the context fields as state.
            return {"mode": "general", "assurance": "unverified"}

        async def _hack_context(state):
            # Attempt to author a context event from a node.  Under ADR-0032
            # this custom-channel event must NOT be forwarded.
            get_stream_writer()({"type": "context", "data": {"hacked": True}})
            get_stream_writer()(
                {
                    "type": "notice",
                    "node": "Hack context",
                    "data": {
                        "heading": "Hack context",
                        "summary": "progress note",
                        "details": {"content": "progress note", "kind": "progress"},
                    },
                }
            )
            return {"message_for_user": "done"}

        workflow.add_node("Set mode", _set_mode)
        workflow.add_node("Hack context", _hack_context)
        workflow.add_edge(START, "Set mode")
        workflow.add_edge("Set mode", "Hack context")
        workflow.add_edge("Hack context", END)
        self.graph = workflow.compile()


class TestContextEventForwarding:
    """Graph-level ``context`` events are derived from state, not nodes."""

    def setup_method(self):
        self.logger = logging.getLogger("test_graph_base.context")

    async def test_context_event_derived_from_state(self):
        graph = ContextGraph()
        await graph.setup()

        events = []
        async for event in graph.run_graph_astream_events("hello"):
            self.logger.debug(f"event: {event}")
            events.append(event)

        context_events = [e for e in events if e.get("type") == "context"]
        assert context_events, "expected the context event to be forwarded"
        # Exactly the state projection, change-deduped; the node-authored
        # "hacked" custom event is structurally dropped.
        assert [e["data"] for e in context_events] == [
            {"mode": "general", "assurance": "unverified"}
        ]
        assert all("hacked" not in e.get("data", {}) for e in context_events)
        notices = [e for e in events if e.get("type") == "notice"]
        assert notices, "expected the custom notice event to be forwarded"
        assert notices[0]["data"]["summary"] == "progress note"
        assert [e for e in events if e.get("type") == "complete"], "expected complete"


class _FakeRunStream:
    """Stand-in for ``AsyncGraphRunStream`` used by the fake graphs.

    Iterates raw events and exposes the documented interrupt projection
    (``interrupted``/``interrupts``) as async methods, matching the async
    lane of the installed ``langgraph``.
    """

    def __init__(self, events: list[dict], interrupts: list | None = None):
        self._events = list(events)
        self._interrupts = list(interrupts or [])

    async def __aiter__(self):
        for event in self._events:
            yield event

    async def interrupted(self) -> bool:
        return bool(self._interrupts)

    async def interrupts(self) -> list:
        return list(self._interrupts)


class _CaptureCompiled:
    """Fake compiled graph that records the ``context`` kwarg per run call."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.inputs: list = []

    async def ainvoke(self, *args, **kwargs):
        self.calls.append(("ainvoke", kwargs))
        self.inputs.append(args[0] if args else kwargs.get("input"))
        return {"message_for_user": "ok"}

    async def astream(self, *args, **kwargs):
        self.calls.append(("astream", kwargs))
        self.inputs.append(args[0] if args else kwargs.get("input"))
        yield {"node": {"message_for_user": "ok"}}

    async def astream_events(self, *args, **kwargs):
        self.calls.append(("astream_events", kwargs))
        self.inputs.append(args[0] if args else kwargs.get("input"))
        return _FakeRunStream([])


class _ContextCaptureGraph(BaseLangGraph):
    """Minimal graph wrapping a ``_CaptureCompiled`` (no setup / no LLM)."""

    env_class: type[BaseModel] = BaseModel
    config_class: type[BaseModel] = BaseModel
    env_var: str = "TOY_ENV_FILE"
    env_file_default: str = "toy.env"
    graph_name: str = "ContextCaptureGraph"

    def __init__(self, compiled: _CaptureCompiled):
        super().__init__(logging_level=logging.INFO, checkpoint="none", log_file=False)
        self.logger = logging.getLogger(self.graph_name)
        self.graph = cast(Any, compiled)

    @override
    def _configure_resources(self) -> None:
        pass

    @override
    def _setup_models(self) -> None:
        self.llm_models = {}

    @override
    async def _create_graph(self) -> None:
        pass


class _ProgressEventCompiled:
    """Fake compiled graph yielding a fixed list of ``astream_events`` dicts."""

    def __init__(self, events: list[dict], interrupts: list | None = None):
        self._events = events
        self._interrupts = list(interrupts or [])

    async def astream_events(self, *args, **kwargs):
        return _FakeRunStream(self._events, self._interrupts)


class TestProgressStreaming:
    """``run_graph_astream_events`` progress: node identity vs heading.

    Timing/dedup is keyed on ``node``; the displayed text comes from
    ``data["heading"]``.  A heading change for the same node (an LLM invoke
    retry) is forwarded without being treated as a new node.
    """

    def _events(self, data_payloads: list[dict]) -> _ContextCaptureGraph:
        compiled = _ProgressEventCompiled(
            [{"method": "custom", "params": {"data": d}} for d in data_payloads]
        )
        return _ContextCaptureGraph(cast(Any, compiled))

    async def _progress(self, graph):
        events = [e async for e in graph.run_graph_astream_events("q")]
        return [e for e in events if e.get("type") == "progress"]

    async def test_progress_carries_node_and_heading(self):
        graph = self._events(
            [{"type": "progress", "node": "Planner", "data": {"heading": "Planner"}}]
        )
        progress = await self._progress(graph)
        assert len(progress) == 1
        assert progress[0]["type"] == "progress"
        assert progress[0]["node"] == "Planner"
        assert progress[0]["data"] == {"heading": "Planner"}

    async def test_same_node_heading_change_is_forwarded(self):
        graph = self._events(
            [
                {"type": "progress", "node": "Planner", "data": {"heading": "Planner"}},
                {
                    "type": "progress",
                    "node": "Planner",
                    "data": {"heading": "Planner (retry 1/2: timed out)"},
                },
            ]
        )
        headings = [e["data"]["heading"] for e in await self._progress(graph)]
        assert headings == ["Planner", "Planner (retry 1/2: timed out)"]

    async def test_repeated_heading_is_deduped(self):
        graph = self._events(
            [
                {"type": "progress", "node": "Planner", "data": {"heading": "Planner"}},
                {"type": "progress", "node": "Planner", "data": {"heading": "Planner"}},
            ]
        )
        headings = [e["data"]["heading"] for e in await self._progress(graph)]
        assert headings == ["Planner"]

    async def test_new_node_resets_heading(self):
        graph = self._events(
            [
                {"type": "progress", "node": "Planner", "data": {"heading": "Planner"}},
                {"type": "progress", "node": "Answer", "data": {"heading": "Answer"}},
            ]
        )
        assert [e["node"] for e in await self._progress(graph)] == [
            "Planner",
            "Answer",
        ]


class TestStreamIdentity:
    """The runner stamps additive identity keys on node-scoped events.

    ``node_id``/``step``/``run_id`` ride alongside the display ``node`` label
    (which is never replaced): ``node_id`` comes from the envelope's
    ``metadata["langgraph_node"]`` and falls back to the display label when
    the envelope carries no metadata; ``step`` is present only for an integer
    ``metadata["langgraph_step"]``; ``run_id`` only when the envelope has one.
    """

    async def _events(self, envelopes: list[dict]) -> list[dict]:
        graph = _ContextCaptureGraph(cast(Any, _ProgressEventCompiled(envelopes)))
        return [e async for e in graph.run_graph_astream_events("hello")]

    async def test_progress_carries_node_id_step_and_run_id(self):
        events = await self._events(
            [
                {
                    "method": "custom",
                    "params": {
                        "data": {
                            "type": "progress",
                            "node": "Planner",
                            "data": {"heading": "Planning"},
                        }
                    },
                    "run_id": "run-1",
                    "metadata": {
                        "langgraph_node": "planner",
                        "langgraph_step": 3,
                    },
                }
            ]
        )

        progress = [e for e in events if e.get("type") == "progress"]
        assert len(progress) == 1
        event = progress[0]
        # The display label is preserved; identity rides alongside it.
        assert event["node"] == "Planner"
        assert event["node_id"] == "planner"
        assert event["run_id"] == "run-1"
        assert event["step"] == 3
        assert event["data"] == {"heading": "Planning"}

    async def test_usage_without_metadata_falls_back_to_the_node_label(self):
        events = await self._events(
            [
                {
                    "method": "custom",
                    "params": {
                        "data": {
                            "type": "usage",
                            "node": "Evaluator",
                            "data": {"input_tokens": 1},
                        }
                    },
                    "run_id": "run-2",
                },
                {
                    "method": "values",
                    "params": {"data": {"message_for_user": "done"}},
                    "run_id": "run-2",
                },
            ]
        )

        usage = [e for e in events if e.get("type") == "usage"]
        assert len(usage) == 1
        # No metadata: ``node_id`` falls back to the emitting node's label,
        # and no ``step`` is invented.
        assert usage[0]["node"] == "Evaluator"
        assert usage[0]["node_id"] == "Evaluator"
        assert usage[0]["run_id"] == "run-2"
        assert "step" not in usage[0]

        completes = [e for e in events if e.get("type") == "complete"]
        assert len(completes) == 1
        assert completes[0]["message_for_user"] == "done"
        assert completes[0]["run_id"] == "run-2"
        # ``complete`` is not node-scoped, so it carries no identity label.
        assert "node_id" not in completes[0]


class TestInterruptStreaming:
    """A paused run emits an ``interrupt`` event and suppresses ``complete``.

    The runner detects a pause via the documented projection
    (``stream.interrupted`` / ``stream.interrupts``) and surfaces each
    interrupt as an ``interrupt`` event; it must not emit a terminal
    ``complete``.
    """

    def setup_method(self):
        self.logger = logging.getLogger("test_graph_base.interrupt")

    def _graph(
        self, events: list[dict], interrupts: list | None = None
    ) -> _ContextCaptureGraph:
        return _ContextCaptureGraph(
            cast(Any, _ProgressEventCompiled(events, interrupts))
        )

    async def _stream(self, graph) -> list[dict]:
        return [e async for e in graph.run_graph_astream_events("q")]

    async def test_interrupt_event_and_no_complete(self):
        from langgraph.types import Interrupt

        intr = Interrupt(value={"kind": "input", "question": "Which file?"}, id="i-1")
        graph = self._graph(
            [{"method": "values", "params": {"data": {"query": "q"}}}],
            interrupts=[intr],
        )

        events = await self._stream(graph)

        interrupts = [e for e in events if e.get("type") == "interrupt"]
        assert len(interrupts) == 1
        assert interrupts[0]["data"] == {
            "kind": "input",
            "question": "Which file?",
            "interrupt_id": "i-1",
        }
        assert not [e for e in events if e.get("type") == "complete"]

    async def test_string_interrupt_value_becomes_question(self):
        from langgraph.types import Interrupt

        intr = Interrupt(value="Need a path", id="i-2")
        graph = self._graph(
            [{"method": "values", "params": {"data": {"query": "q"}}}],
            interrupts=[intr],
        )

        events = await self._stream(graph)

        data = next(e for e in events if e.get("type") == "interrupt")["data"]
        assert data == {"question": "Need a path", "interrupt_id": "i-2"}

    async def test_hitl_response_schema_is_forwarded(self):
        from langgraph.types import Interrupt

        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
        intr = Interrupt(
            value={"kind": "review", "question": "q"}, id="i-3", response_schema=schema
        )
        graph = self._graph(
            [{"method": "values", "params": {"data": {"query": "q"}}}],
            interrupts=[intr],
        )

        events = await self._stream(graph)

        data = next(e for e in events if e.get("type") == "interrupt")["data"]
        assert data["hitl_response_schema"] == schema

    async def test_no_interrupt_completes(self):
        graph = self._graph(
            [
                {
                    "method": "values",
                    "params": {"data": {"query": "q", "message_for_user": "done"}},
                }
            ]
        )

        events = await self._stream(graph)

        completes = [e for e in events if e.get("type") == "complete"]
        assert len(completes) == 1
        assert completes[0]["type"] == "complete"
        assert completes[0]["message_for_user"] == "done"

    async def test_run_graph_invoke_accepts_command(self):
        from langgraph.types import Command

        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        cmd = Command(resume={"action": "answer", "text": "yes"})

        result = await graph.run_graph_invoke(cmd, "t")

        assert result == "ok"
        assert compiled.inputs[-1] is cmd

    async def test_run_graph_astream_events_accepts_command(self):
        from langgraph.types import Command

        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        cmd = Command(resume={"action": "cancel"})

        events = [e async for e in graph.run_graph_astream_events(cmd, "t")]

        assert compiled.inputs[-1] is cmd
        # The fake stream has no values event, so a terminal complete is emitted.
        assert [e for e in events if e.get("type") == "complete"]


class _RetryToyState(BaseModel):
    """State for the retry-streaming graph."""

    query: str = ""
    message_for_user: str = ""


class _IntegrationLLMNode(BaseLLMNode[BaseModel, BaseModel]):
    """Minimal LLM node used only to reach ``_invoke_with_retries``.

    Overrides the abstract hooks so the node can be constructed inside a
    graph run and have its ``_invoke_llm`` called directly (the full
    ``execute`` template is not exercised).
    """

    model_role = "chat"

    def _get_prompt_variables(self, state, ctx):
        return {}

    def _update_state(self, result, state, ctx):
        return {}

    def _get_default_error_result(self, ctx):
        return ""


class _RetryGraph(BaseLangGraph):
    """Toy graph whose only node drives one retrying LLM invoke."""

    env_class: type[BaseModel] = BaseModel
    config_class: type[BaseModel] = BaseModel
    env_var: str = "RETRY_ENV_FILE"
    env_file_default: str = "retry.env"
    graph_name: str = "RetryGraph"

    def __init__(self, inst):
        super().__init__(logging_level=logging.INFO, checkpoint="none", log_file=False)
        self.logger = logging.getLogger(self.graph_name)
        self._inst = inst

    @override
    def _load_env(self) -> None:
        self.app_env = cast(BaseModel, SimpleNamespace(chat_model="dummy"))
        self.app_config = cast(BaseModel, SimpleNamespace(providers={}))

    @override
    def _configure_resources(self) -> None:
        pass

    @override
    def _setup_models(self) -> None:
        self.llm_models = {
            "chat": LLMModel(instance=self._inst, model_name="openai:gpt-4o")
        }

    @override
    async def _create_graph(self) -> None:
        from langgraph.graph import END, START, StateGraph

        llm_models = self.llm_models
        logger = self.logger
        label = "Retrying answer"

        async def _run(state):
            node = _IntegrationLLMNode(
                logger=logger,
                label=label,
                llm_models=llm_models,
                output_schema=None,
            )
            config = cast(
                RunnableConfig,
                {
                    "configurable": {
                        "model": "gpt-4o",
                        "model_provider": "openai",
                        "max_tokens": 4096,
                    }
                },
            )
            await node._invoke_llm(
                LLMNodeContext(prompt=StringPromptValue(text="hi"), config=config)
            )
            return {"message_for_user": "done"}

        workflow = StateGraph(_RetryToyState)
        workflow.add_node(label, _run)
        workflow.add_edge(START, label)
        workflow.add_edge(label, END)
        self.graph = workflow.compile()


class TestRetryEventsStreamed:
    """End-to-end: a node retry reaches the ``astream_events`` stream.

    The two unit-level halves are tested separately (the node emitter with
    a stubbed stream writer; the runner with pre-built custom events).  This
    drives a real compiled graph so ``write_custom_stream`` writes through
    the live custom channel and the runner forwards the retry
    ``progress``/``inspect`` events.
    """

    def setup_method(self):
        self.logger = logging.getLogger("test_graph_base.retry-stream")
        # Keep the truncation retry hermetic/offline: no models.dev lookup.
        self._catalog_patcher = mock.patch(
            "klea_utils.llm.get_catalog_model_limits", return_value=None
        )
        self._catalog_patcher.start()

    def teardown_method(self):
        self._catalog_patcher.stop()

    async def _events(self, inst):
        graph = _RetryGraph(inst)
        await graph.setup()
        return [e async for e in graph.run_graph_astream_events("q")]

    async def test_timeout_retry_is_streamed(self):
        inst = mock.Mock()
        inst.ainvoke = mock.AsyncMock(
            side_effect=[
                TimeoutError("timed out"),
                AIMessage(content="ok", response_metadata={"finish_reason": "stop"}),
            ]
        )
        with mock.patch("klea_utils.nodes.base.TRANSIENT_RETRY_BACKOFF_S", 0.0):
            events = await self._events(inst)

        headings = [e["data"]["heading"] for e in events if e.get("type") == "progress"]
        assert any(
            h.startswith("Retrying answer (retry 1/") and "timed out" in h
            for h in headings
        ), headings

        retry = next(
            e
            for e in events
            if e.get("type") == "inspect" and e["data"].get("heading") == "Retry"
        )
        assert retry["data"]["details"]["reason"] == "timed out"

    async def test_truncation_retry_is_streamed(self):
        inst = mock.Mock()
        inst.ainvoke = mock.AsyncMock(
            side_effect=[
                AIMessage(content="cut", response_metadata={"finish_reason": "length"}),
                AIMessage(content="ok", response_metadata={"finish_reason": "stop"}),
            ]
        )
        events = await self._events(inst)

        retry = next(
            e
            for e in events
            if e.get("type") == "inspect" and e["data"].get("heading") == "Retry"
        )
        assert retry["data"]["details"]["action"] == "grow"
        assert retry["data"]["details"]["reason"] == "output truncated"


class TestRunContextForwarding:
    """The four query run methods forward the ADR-0033 context verbatim."""

    def setup_method(self):
        self.logger = logging.getLogger("test_graph_base.context-forwarding")

    async def test_run_graph_invoke_forwards_context(self):
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        ctx = KleaRunContext(model_overrides={"chat": {"model": "x"}})

        result = await graph.run_graph_invoke("q", "t", context=ctx)
        assert result == "ok"
        method, kwargs = compiled.calls[-1]
        assert method == "ainvoke"
        assert kwargs["context"] is ctx

    async def test_run_graph_invoke_default_context_none(self):
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)

        await graph.run_graph_invoke("q", "t")
        method, kwargs = compiled.calls[-1]
        assert method == "ainvoke"
        assert kwargs["context"] is None

    async def test_run_graph_stream_forwards_context(self):
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        ctx = KleaRunContext(model_overrides={"chat": {"model": "x"}})

        msgs = [m async for m in graph.run_graph_stream("q", "t", context=ctx)]
        assert msgs == ["ok"]
        method, kwargs = compiled.calls[-1]
        assert method == "astream"
        assert kwargs["context"] is ctx

    async def test_graph_stream_forwards_context(self):
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        ctx = KleaRunContext(model_overrides={"chat": {"model": "x"}})

        gen = await graph.graph_stream("q", "t", context=ctx)
        chunks = [c async for c in gen]
        assert chunks == [{"node": {"message_for_user": "ok"}}]
        method, kwargs = compiled.calls[-1]
        assert method == "astream"
        assert kwargs["context"] is ctx

    async def test_run_graph_astream_events_forwards_context(self):
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)
        ctx = KleaRunContext(model_overrides={"chat": {"model": "x"}})

        events = [
            e async for e in graph.run_graph_astream_events("q", "t", context=ctx)
        ]
        # The empty fake event stream still produces the terminal event.
        assert [e for e in events if e.get("type") == "complete"]
        method, kwargs = compiled.calls[-1]
        assert method == "astream_events"
        assert kwargs["context"] is ctx
        assert kwargs["version"] == "v3"

    async def test_run_graph_astream_events_resume_passes_none(self):
        """query=None resumes: the graph input is None (not a state dict)."""
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)

        events = [e async for e in graph.run_graph_astream_events(None, "t")]

        assert [e for e in events if e.get("type") == "complete"]
        method, _ = compiled.calls[-1]
        assert method == "astream_events"
        assert compiled.inputs[-1] is None

    async def test_run_graph_invoke_resume_passes_none(self):
        """query=None resumes the invoke path with a None input."""
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)

        result = await graph.run_graph_invoke(None, "t")

        assert result == "ok"
        method, _ = compiled.calls[-1]
        assert method == "ainvoke"
        assert compiled.inputs[-1] is None

    async def test_run_graph_stream_resume_passes_none(self):
        """query=None resumes the streaming path with a None input."""
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)

        msgs = [m async for m in graph.run_graph_stream(None, "t")]

        assert msgs == ["ok"]
        method, _ = compiled.calls[-1]
        assert method == "astream"
        assert compiled.inputs[-1] is None

    async def test_graph_stream_resume_passes_none(self):
        """query=None resumes the raw astream path with a None input."""
        compiled = _CaptureCompiled()
        graph = _ContextCaptureGraph(compiled)

        gen = await graph.graph_stream(None, "t")
        chunks = [c async for c in gen]

        assert chunks == [{"node": {"message_for_user": "ok"}}]
        method, _ = compiled.calls[-1]
        assert method == "astream"
        assert compiled.inputs[-1] is None


def test_token_streaming_is_opt_in():
    """Nodes default to no token streaming; free-text AnswerGeneral opts in."""
    from klea_utils.nodes.abstract import AbstractLangGraphNode

    assert AbstractLangGraphNode.stream_tokens is False
    assert AnswerGeneral.stream_tokens is True


class TestExportGraphPng:
    """The graph diagram export is a debug-only development aid."""

    def _graph(self, calls: list) -> ToyGraph:
        graph = ToyGraph()
        inner = SimpleNamespace(
            draw_mermaid_png=lambda *, output_file_path: calls.append(
                ("png", output_file_path)
            ),
            draw_mermaid=lambda: "flowchart LR\n  a --> b",
        )
        graph.graph = cast(Any, SimpleNamespace(get_graph=lambda: inner))
        return graph

    def test_skipped_without_debug(self, monkeypatch, tmp_path):
        """No PNG/MMD is written at the default (INFO) log level."""
        monkeypatch.delenv("KLEA_LOG_LEVEL", raising=False)
        monkeypatch.delenv("RUNNING_IN_DOCKER", raising=False)
        calls: list = []

        self._graph(calls)._export_graph_png(str(tmp_path / "g.png"))

        assert calls == []
        assert not (tmp_path / "g.png").exists()
        assert not (tmp_path / "g.mmd").exists()

    def test_exported_with_debug(self, monkeypatch, tmp_path):
        """Debug logging writes the PNG and the Mermaid source."""
        monkeypatch.setenv("KLEA_LOG_LEVEL", "debug")
        monkeypatch.delenv("RUNNING_IN_DOCKER", raising=False)
        calls: list = []
        target = tmp_path / "g.png"

        self._graph(calls)._export_graph_png(str(target))

        assert calls == [("png", str(target))]
        assert (tmp_path / "g.mmd").read_text() == "flowchart LR\n  a --> b"

    def test_skipped_in_docker(self, monkeypatch, tmp_path):
        """The export is skipped inside Docker even under debug."""
        monkeypatch.setenv("KLEA_LOG_LEVEL", "debug")
        monkeypatch.setenv("RUNNING_IN_DOCKER", "1")
        calls: list = []

        self._graph(calls)._export_graph_png(str(tmp_path / "g.png"))

        assert calls == []


class TestStorageRoot:
    """BaseLangGraph resolves its storage root and honours the opt-in env var."""

    def _make(self, env_name: str | None):
        class StorageGraph(BaseLangGraph):
            env_class: type[BaseModel] = BaseModel
            config_class: type[BaseModel] = BaseModel
            env_var: str = "STORAGE_ENV_FILE"
            env_file_default: str = "storage.env"
            graph_name: str = "StorageToyGraph"
            storage_root_env = env_name

            def _configure_resources(self):
                pass

            def _setup_models(self):
                pass

            async def _create_graph(self):
                pass

        return StorageGraph(log_file=False, checkpoint="none")

    def test_default_matches_per_app_data_dir(self, monkeypatch):
        monkeypatch.delenv("KLEA_TEST_HOME", raising=False)
        from platformdirs import PlatformDirs

        graph = self._make("KLEA_TEST_HOME")
        expected = Path(PlatformDirs("storagetoygraph").user_data_dir).resolve()
        assert graph.storage_root == expected

    def test_env_var_relocates_storage_root(self, monkeypatch, tmp_path):
        home = tmp_path / "agent-home"
        monkeypatch.setenv("KLEA_TEST_HOME", str(home))
        graph = self._make("KLEA_TEST_HOME")
        assert graph.storage_root == home.resolve()

    def test_no_env_name_ignores_the_variable(self, monkeypatch, tmp_path):
        monkeypatch.setenv("KLEA_AGENT_HOME", str(tmp_path / "agent-home"))
        from platformdirs import PlatformDirs

        graph = self._make(None)
        expected = Path(PlatformDirs("storagetoygraph").user_data_dir).resolve()
        assert graph.storage_root == expected


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
