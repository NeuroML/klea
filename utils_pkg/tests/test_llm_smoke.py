#!/usr/bin/env python3
"""
On-demand live LLM smoke test: one minimal ping per configured model.

File: tests/test_llm_smoke.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>

This module is opt-in.  It makes exactly one tiny request per model in the
comma-separated ``KLEA_SMOKE_MODELS`` environment variable, through the same
direct invoke path an agent node uses (``BaseLLMNode._invoke_llm``) -- no
``KleaAgent``, no ``setup()``, no MCP client, no server.  It is used to check
that a provider's model ids still answer, so it carries the ``localonly``
mark (deselected by ``scripts/run_tests.sh``) in addition to the dedicated
``llmsmoke`` mark (selected by the model-smoke workflow)::

    KLEA_SMOKE_MODELS="openrouter:org/model:free" OPENROUTER_API_KEY=... \
        pytest -m llmsmoke tests/test_llm_smoke.py

When the model list is unset/empty, or the provider's credential is missing,
the test skips instead of failing: the smoke run is never required for a
normal test pass.
"""

import logging
import os
from typing import Any
from unittest import mock

import pytest
from klea_utils.graph.context import KleaRunContext
from klea_utils.llm import (
    LLMModel,
    create_configurable_model,
    parse_model_name,
    provider_api_key_env,
)
from klea_utils.nodes.base import BaseLLMNode
from klea_utils.nodes.context import LLMNodeContext
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.prompt_values import ChatPromptValue
from langgraph.runtime import Runtime
from pydantic import BaseModel

logger = logging.getLogger(__name__)

#: Both marks: ``localonly`` keeps the standard test runs offline, ``llmsmoke``
#: lets the model-smoke workflow select exactly this module.
pytestmark = [pytest.mark.localonly, pytest.mark.llmsmoke]

#: Environment variable holding the comma-separated models to ping.
MODELS_ENV = "KLEA_SMOKE_MODELS"

#: One-line system prompt; the human turn is the ping.
SYSTEM_PROMPT = "You are a smoke test. Reply to every message."

#: The human turn sent to each model.
PING = "ping"


def _smoke_models() -> list[str]:
    """Return the models named in ``KLEA_SMOKE_MODELS``, in order.

    Blank entries and surrounding whitespace are dropped, so a trailing comma
    or a ``""`` value yields no models at all.

    :returns: The configured model strings (possibly empty).
    """
    raw = os.environ.get(MODELS_ENV, "")
    return [model.strip() for model in raw.split(",") if model.strip()]


def _missing_credential(model: str) -> str | None:
    """Return the credential env var *model* needs but does not have.

    The provider's key variable mirrors what the LangChain SDK reads (see
    :func:`klea_utils.llm.provider_api_key_env`).  Providers that need no key
    (for example ``ollama``) report ``None``.

    :param model: Provider-prefixed model string, e.g. ``openai:gpt-4o``.
    :returns: The missing env var name, or ``None`` when the ping can run.
    """
    provider = parse_model_name(model).provider or ""
    env_var = provider_api_key_env(provider)
    if env_var and not os.environ.get(env_var):
        return env_var
    return None


class _SmokeNode(BaseLLMNode[BaseModel, BaseModel]):
    """Minimal LLM node: one plain invoke, no schema and no tools."""

    model_role = "chat"

    def _get_prompt_variables(self, state: Any, ctx: Any) -> dict[str, Any]:
        return {}

    def _update_state(self, result: Any, state: Any, ctx: Any) -> dict[str, Any]:
        return {}

    def _get_default_error_result(self, ctx: Any) -> str:
        return ""


@pytest.mark.parametrize("model", _smoke_models() or [None], ids=lambda m: m or "unset")
async def test_llm_ping(model: str | None) -> None:
    """Ping one model once and require a non-empty reply.

    With no model configured the single collected case skips (rather than
    collecting zero tests), so a misconfigured smoke run is visible as a skip.

    :param model: Model string from ``KLEA_SMOKE_MODELS``, or ``None``.
    """
    if not model:
        pytest.skip(
            f"set {MODELS_ENV} to a comma-separated model list to run this smoke test"
        )

    missing = _missing_credential(model)
    if missing:
        pytest.skip(f"{missing} is not set; cannot ping {model}")

    # A configurable model materialises the provider client per invoke, so no
    # provider API key needs to be present at import time.
    inst = create_configurable_model(logger=logger)
    node = _SmokeNode(
        logger=logger,
        label="smoke",
        llm_models={"chat": LLMModel(instance=inst, model_name=model)},
        output_schema=None,
    )

    prompt = ChatPromptValue(
        messages=[
            SystemMessage(content=SYSTEM_PROMPT),
            HumanMessage(content=PING),
        ]
    )

    # ``_build_invoke_config`` reads ``get_runtime().context`` ambiently; a
    # direct call outside a graph run needs an empty run context stubbed in
    # (see tests/test_llm_invoke_retries.py).
    runtime = Runtime(context=KleaRunContext(model_overrides={}))
    with mock.patch("klea_utils.nodes.base.get_runtime", return_value=runtime):
        config = node._build_invoke_config(LLMNodeContext(prompt=prompt))
        response = await node._invoke_llm(LLMNodeContext(prompt=prompt, config=config))

    text = response.content
    assert isinstance(text, str), f"expected a text reply, got {type(text)!r}"
    assert text.strip(), f"empty response from {model}"
