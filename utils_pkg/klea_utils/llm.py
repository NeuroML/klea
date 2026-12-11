#!/usr/bin/env python3
"""
LLM related utils

See ``devdocs/system/structured-output-fallback.md``; ADRs 0014 (runtime
model switching), 0017 (invoke retry) and 0028 (prompt cache).

File: klea_rag/llm.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from textwrap import dedent
from typing import Any, Literal, NamedTuple, cast

from json_repair import repair_json
from langchain_core.exceptions import OutputParserException
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.prompt_values import PromptValue
from langgraph.types import RunnableConfig
from pydantic import BaseModel, ValidationError

from .errors import LLMInvocationErrorCategory
from .imports import require_extra
from .models_catalog import (
    MODELS_DEV_PROVIDERS_IGNORED,
    get_catalog_model_capabilities,
    get_catalog_model_limits,
    get_provider_api_key_env,
    get_provider_endpoint,
    probe_endpoint_model_limits,
)
from .plogging import mask_sensitive

logger = logging.getLogger(__name__)


class ParsedModelName(NamedTuple):
    """Parsed components of a model name string."""

    provider: str | None
    model_name: str
    suffix: str | None
    #: Optional variant, taken from a trailing ``#variant`` segment.
    variant: str | None = None


#: Providers where ``model:tag`` is part of the model id itself (not a Klea
#: suffix).  Example: ``ollama:qwen3:0.6b``, ``openrouter:org/model:free``.
PROVIDERS_WITH_MODEL_TAG: frozenset[str] = frozenset({"ollama", "openrouter"})


def _split_variant(model: str) -> tuple[str, str | None]:
    """Split a model id into the model name and an optional ``#variant``.

    The split is on the *last* ``#`` so an id that contains one is kept
    whole; an empty variant (a trailing ``#``) becomes ``None``, and a
    ``#`` without a model in front of it is left untouched, so the
    no-variant path is unchanged.

    :param model: Model id, possibly carrying a ``#variant`` segment.
    :returns: The model id and the variant, or ``None``.
    """
    name, sep, variant = model.rpartition("#")
    if not sep or not name:
        return model, None
    return name, (variant or None)


def parse_model_name(raw: str) -> ParsedModelName:
    """Split a model name into provider, model identifier, and suffix.

    Follows the ``provider:model_id`` convention.  The provider is
    expected to be explicitly included; no provider inference is done.

    With three segments the third is usually a ``suffix`` (provider hint,
    URL, and so on).  For ``ollama`` and ``openrouter`` it is kept on the
    model name instead, because those providers use ``model:tag`` ids.

    A trailing ``#variant`` on the model part is split off into
    :attr:`ParsedModelName.variant` (on the last ``#``; an empty variant
    means no variant).  Without a ``#`` the model part is untouched.

    Examples:

    * ``ollama:bge-m3:latest`` -> provider=ollama, model=bge-m3:latest, suffix=None
    * ``openrouter:recursive/flint-v1.0:free`` -> provider=openrouter, model=recursive/flint-v1.0:free, suffix=None
    * ``huggingface:org/model:auto`` -> provider=huggingface, model=org/model, suffix=auto
    * ``custom:model:https://example.com/v1`` -> provider=custom, model=model, suffix=https://example.com/v1
    * ``openai:gpt-4o`` -> provider=openai, model=gpt-4o, suffix=None
    * ``bge-m3`` -> provider=None, model=bge-m3, suffix=None
    * ``openai:gpt-4o#thinking`` -> provider=openai, model=gpt-4o, variant=thinking

    :param raw: Model name with optional provider prefix
    :returns: Parsed model name components
    """
    parts = raw.split(":", 2)

    if len(parts) == 1:
        model_name, variant = _split_variant(raw)
        return ParsedModelName(
            provider=None, model_name=model_name, suffix=None, variant=variant
        )

    provider = parts[0].lower()
    if not provider:
        raise ValueError(f"Invalid model name {raw!r}: missing provider before ':'")
    if not parts[1]:
        raise ValueError(f"Invalid model name {raw!r}: missing model after ':'")

    if len(parts) == 2:
        model_name, variant = _split_variant(parts[1])
        return ParsedModelName(
            provider=provider, model_name=model_name, suffix=None, variant=variant
        )

    if provider in PROVIDERS_WITH_MODEL_TAG:
        model_name, variant = _split_variant(f"{parts[1]}:{parts[2]}")
        return ParsedModelName(
            provider=provider, model_name=model_name, suffix=None, variant=variant
        )

    model_name, variant = _split_variant(parts[1])
    return ParsedModelName(
        provider=provider, model_name=model_name, suffix=parts[2], variant=variant
    )


#: Providers that do not take a custom URL in the model string.  For
#: ``ollama`` / ``openrouter`` the third segment is a model tag; for
#: ``huggingface`` it is the inference provider
#: (``huggingface:org/model:novita``).  The model UIs hide the URL field
#: for these.
PROVIDERS_WITHOUT_CUSTOM_URL: frozenset[str] = frozenset(
    {"ollama", "openrouter", "huggingface"}
)


def join_model_string(
    provider: str | None,
    model_name: str,
    suffix: str | None = None,
    variant: str | None = None,
) -> str:
    """Join model name components back into a model string.

    The inverse of :func:`parse_model_name`, used by the model selection
    UIs on save.  Gives ``provider:model_name``, or
    ``provider:model_name:suffix`` when a suffix (e.g. a custom endpoint
    URL) is set.  A variant is re-appended to the model part as
    ``model_name#variant``; without one the string is exactly what it
    would have been before.

    Without a provider the model name is returned as it is, so a full
    model string typed straight into the model field still works.

    :param provider: Klea provider id, e.g. ``"openai"``.
    :param model_name: Model id within the provider, e.g. ``"gpt-4o"``.
    :param suffix: Optional third segment.
    :param variant: Optional variant, appended as ``#variant``.
    :returns: The model string, or ``""`` when no model name is set.
    """
    provider = (provider or "").strip().lower()
    model_name = model_name.strip()
    suffix = (suffix or "").strip()
    variant = (variant or "").strip()
    if not model_name:
        return ""
    if variant:
        model_name = f"{model_name}#{variant}"
    if not provider:
        return model_name
    return f"{provider}:{model_name}:{suffix}" if suffix else f"{provider}:{model_name}"


#: HuggingFace provider id.  Its backend is selected by the third
#: model-string segment: ``huggingface:<model>`` (or an inference provider /
#: routing policy) uses the hosted Inference Providers API, while
#: ``huggingface:<model>:local`` runs the model locally with the pipeline
#: backend.
HUGGINGFACE_PROVIDER = "huggingface"
#: Suffix selecting the local (pipeline) HuggingFace backend.
HUGGINGFACE_LOCAL_SUFFIX = "local"
#: Inference provider used for the hosted backend when none is given (the
#: HuggingFace router's default selection).
HUGGINGFACE_DEFAULT_INFERENCE_PROVIDER = "auto"
#: HuggingFace routing policies.  Unlike a concrete provider name these must
#: be appended to the model id: the client's ``provider`` argument accepts
#: only ``auto`` or a concrete provider name, not a policy.
HUGGINGFACE_ROUTING_POLICIES: frozenset[str] = frozenset(
    {"cheapest", "fastest", "preferred"}
)


class HuggingFaceBackend(NamedTuple):
    """Resolved HuggingFace backend for a model string suffix.

    ``backend`` is the ``ChatHuggingFace`` backend (``"pipeline"`` or
    ``"endpoint"``), ``model_id`` is the repo id to pass (with a routing
    policy appended for the hosted backend), and ``kwargs`` are the
    ``from_model_id`` kwargs to inject (``backend`` and, for the hosted
    backend, ``provider``).
    """

    backend: str
    model_id: str
    kwargs: dict[str, Any]


def resolve_huggingface_backend(
    model_name: str, suffix: str | None
) -> HuggingFaceBackend:
    """Resolve the HuggingFace backend from a model name and its suffix.

    ``:local`` selects the local pipeline backend; any other suffix is an
    inference provider (``auto`` when absent) for the hosted Inference
    Providers API.  The routing policies (:data:`HUGGINGFACE_ROUTING_POLICIES`)
    are appended to the model id instead of being passed as ``provider``,
    because the HuggingFace client's ``provider`` argument accepts only
    ``auto`` or a concrete provider name.

    :param model_name: HuggingFace repo id, e.g. ``"openai/gpt-oss-20b"``.
    :param suffix: Third model-string segment, or ``None``.
    :returns: The resolved :class:`HuggingFaceBackend`.
    """
    suffix = (suffix or "").strip()
    if suffix == HUGGINGFACE_LOCAL_SUFFIX:
        return HuggingFaceBackend(
            backend="pipeline", model_id=model_name, kwargs={"backend": "pipeline"}
        )
    if suffix in HUGGINGFACE_ROUTING_POLICIES:
        return HuggingFaceBackend(
            backend="endpoint",
            model_id=f"{model_name}:{suffix}",
            kwargs={
                "backend": "endpoint",
                "provider": HUGGINGFACE_DEFAULT_INFERENCE_PROVIDER,
            },
        )
    return HuggingFaceBackend(
        backend="endpoint",
        model_id=model_name,
        kwargs={
            "backend": "endpoint",
            "provider": suffix or HUGGINGFACE_DEFAULT_INFERENCE_PROVIDER,
        },
    )


class CredentialScope(NamedTuple):
    """Provider (and, for custom endpoints, endpoint) a credential belongs to.

    API keys are credentials for a provider -- and for an explicit or
    ``custom:`` endpoint, that endpoint -- not for a role or a model.
    Two models sharing a provider (``openai:gpt-4o`` and
    ``openai:gpt-4.1``) share a scope; ``custom:m:<url>`` and any
    ``http(s)`` endpoint suffix scope to that URL.
    """

    provider: str
    endpoint: str | None = None


#: Providers that authenticate locally/anonymously and therefore need no
#: API key.  Used so readiness checks do not flag e.g. a local Ollama
#: deployment as missing a credential.
PROVIDERS_WITHOUT_API_KEY: frozenset[str] = frozenset({"ollama"})


def credential_scope(model_name: str) -> CredentialScope:
    """Return the credential scope for *model_name*.

    :param model_name: Provider-prefixed model string, e.g.
        ``openai:gpt-4o`` or ``custom:model:https://host/v1``.
    :returns: :class:`CredentialScope` -- a lowercased provider and an
        optional endpoint for custom / explicit-URL models.
    """
    parsed = parse_model_name(model_name or "")
    provider = parsed.provider or ""
    endpoint: str | None = None
    if parsed.suffix and (
        parsed.provider == "custom" or parsed.suffix.startswith(("http://", "https://"))
    ):
        endpoint = parsed.suffix
    return CredentialScope(provider=provider, endpoint=endpoint)


def _provider_needs_key(provider: str) -> bool:
    """Return whether *provider* asks for an API key.

    Local providers (e.g. Ollama) authenticate anonymously, so they must
    not be treated as missing a credential.
    """
    return bool(provider) and provider.lower() not in PROVIDERS_WITHOUT_API_KEY


def provider_api_key_env(provider: str) -> str | None:
    """Return the env var holding *provider*'s API key, or ``None``.

    Providers that need no key (see :func:`requires_api_key`) return
    ``None``.  Otherwise mirrors the SDK convention so the UI can report
    whether a credential comes from the environment.
    """
    if not _provider_needs_key(provider):
        return None
    return get_provider_api_key_env(provider)


def requires_api_key(model_name: str) -> bool:
    """Return whether *model_name* needs an API key.

    Accepts either a bare provider id (``openai``, ``ollama``) or a full
    model string (``openai:gpt-4o``, ``huggingface:org/model:local``).
    Local providers (Ollama) and locally-run HuggingFace models
    (``huggingface:<model>:local``) authenticate locally and need no
    credential; every other provider does.  A string that cannot be parsed
    is judged by its provider part; a string with no ``:`` is treated as a
    provider id.
    """
    raw = (model_name or "").strip()
    try:
        parsed = parse_model_name(raw)
    except ValueError:
        # Half-typed ``provider:`` - judge by the provider part.
        return _provider_needs_key(raw.split(":", 1)[0])
    if parsed.provider is None:
        return _provider_needs_key(raw)
    if (
        parsed.provider == HUGGINGFACE_PROVIDER
        and parsed.suffix == HUGGINGFACE_LOCAL_SUFFIX
    ):
        return False
    return _provider_needs_key(parsed.provider)


#: Recognised wire-API endpoint suffixes for ``custom:`` model URLs, mapped to
#: the resolution target ``(model_provider, use_responses_api)``.  A ``None``
#: means the flag is not applicable (or is the provider default) and should be
#: left unset.  Detection is purely URL-path based so no external model list or
#: catalog is needed.
_CUSTOM_ENDPOINT_SURFACES: dict[str, tuple[str, bool | None]] = {
    "/chat/completions": ("openai", False),
    "/responses": ("openai", True),
    "/v1/messages": ("anthropic", None),
}

#: models.dev npm packages that are a known **non-OpenAI** wire surface Klea
#: does not implement (e.g. Google Gemini).  Catalog providers whose npm is
#: one of these are left to LangChain.  Everything else with an ``api`` is
#: treated as OpenAI-shaped -- ``@ai-sdk/openai-compatible``, the vendor
#: packages (``@openrouter/ai-sdk-provider``, ...), and the long tail -- which
#: is the catalog's dominant convention.
_CATALOG_NON_OPENAI_NPM: frozenset[str] = frozenset(
    {
        "@ai-sdk/google",
        "@ai-sdk/google-vertex",
        "@ai-sdk/google-vertex/anthropic",
        "@ai-sdk/amazon-bedrock",
        "@ai-sdk/amazon-bedrock/mantle",
        "@ai-sdk/cohere",
        "@ai-sdk/azure",
    }
)


class CustomEndpoint(NamedTuple):
    """Resolved API surface for a ``custom:`` model endpoint URL.

    ``base_url`` is the URL to hand to the provider SDK (the endpoint resource
    path is stripped, because the SDK appends it again).  ``model_provider`` is
    the LangChain provider to use, and ``use_responses_api`` selects the OpenAI
    Responses API when ``True`` (``None`` leaves the SDK default).
    """

    base_url: str
    model_provider: str
    use_responses_api: bool | None = None


def resolve_custom_endpoint(url: str) -> CustomEndpoint:
    """Detect the wire API surface from a ``custom:`` model endpoint URL.

    The suffix of *url* selects the API surface so that one ``custom:`` model
    string works for any OpenAI-compatible endpoint, the OpenAI Responses API,
    or the Anthropic Messages API (e.g. opencode Go serves different models on
    different surfaces).  Because each provider SDK appends its own resource
    path, the matched suffix is stripped from the returned ``base_url``:

    * ``.../chat/completions`` -> OpenAI Chat Completions (``openai``)
    * ``.../responses``        -> OpenAI Responses API (``openai``, responses)
    * ``.../v1/messages``      -> Anthropic Messages API (``anthropic``;
      the SDK re-appends ``/v1/messages``, so ``.../zen/go`` is returned)

    Any other URL is treated as a plain base URL and defaults to the standard
    OpenAI Chat Completions surface (``openai``, flag unset), preserving the
    behaviour for self-hosted OpenAI-compatible endpoints.

    :param url: The ``custom:`` model string suffix (a base URL or a full
        endpoint URL).
    :returns: The resolved :class:`CustomEndpoint`.
    :raises ValueError: If *url* is empty.
    """
    if not url:
        raise ValueError("Empty custom endpoint URL")

    stripped = url.rstrip("/")
    for suffix, (provider, use_responses_api) in _CUSTOM_ENDPOINT_SURFACES.items():
        if stripped.endswith(suffix):
            base_url = stripped[: -len(suffix)]
            if not base_url:
                raise ValueError(f"Custom endpoint URL {url!r} has no base path")
            logger.debug(
                f"Resolved custom endpoint {url!r} -> provider="
                f"{provider!r}, use_responses_api={use_responses_api!r}, "
                f"{base_url = }"
            )
            return CustomEndpoint(base_url, provider, use_responses_api)

    logger.debug(f"No known endpoint suffix in {url!r}; treating as an OpenAI base URL")
    return CustomEndpoint(url, "openai", None)


def resolve_catalog_provider_endpoint(
    provider: str, model_name: str | None = None
) -> CustomEndpoint | None:
    """Resolve a catalog provider to a wire surface via its models.dev entry.

    Lets a user write ``provider:model`` (e.g. ``openrouter:...``) without an
    explicit URL: the catalog's ``api`` supplies the base URL and its ``npm``
    package identifies the wire protocol.  The wire surface is resolved from
    the npm:

    * ``@ai-sdk/anthropic`` -> Anthropic Messages API
      (``/v1/messages``);
    * ``@ai-sdk/openai`` -> OpenAI Responses API (``/responses``);
    * ``@ai-sdk/openai-compatible`` (and anything else with an ``api``) ->
      OpenAI Chat Completions, the catalog's overwhelming default.

    The npm is resolved *per model* when a model name is given, so gateway
    providers that serve different models on different surfaces (OpenCode,
    OpenRouter, ...) pick the right one -- the catalog records this as a
    per-model ``provider.npm`` override.

    The returned ``base_url`` is what the SDK appends its resource path to.
    For the Anthropic surface the catalog ``api`` typically already ends in
    ``/v1`` (e.g. ``.../anthropic/v1``) while ``ChatAnthropic`` re-appends
    ``/v1/messages``, so a trailing ``/v1`` is stripped here; a full
    ``.../v1/messages`` is handled by :func:`resolve_custom_endpoint`.

    Returns ``None`` when the provider is not in the catalog, has no ``api``
    (native SDK providers resolve their own endpoint), uses a surface Klea
    does not implement (e.g. ``@ai-sdk/google``), or the catalog is
    unavailable -- callers then leave the model string to LangChain.

    :param provider: Klea provider id (e.g. ``"openrouter"``).
    :param model_name: Model identifier within the provider, or ``None``.
    :returns: The resolved :class:`CustomEndpoint`, or ``None``.
    """
    entry = get_provider_endpoint(provider, model_name)
    if entry is None or not entry.api:
        return None

    if entry.npm == "@ai-sdk/anthropic":
        # ``ChatAnthropic`` appends ``/v1/messages`` to ``anthropic_api_url``;
        # drop a trailing ``/v1`` (and any full ``/v1/messages``) first.
        base_url = entry.api.rstrip("/")
        for suffix in ("/v1/messages", "/v1"):
            if base_url.endswith(suffix):
                base_url = base_url[: -len(suffix)]
                break
        logger.debug(
            f"Catalog provider {provider!r} -> anthropic surface, {base_url = }"
        )
        return CustomEndpoint(base_url, "anthropic", None)

    if entry.npm == "@ai-sdk/openai":
        # The native OpenAI SDK surface is the Responses API; its base URL is
        # used as-is (the SDK appends ``/responses``).
        logger.debug(f"Catalog provider {provider!r} -> openai responses surface")
        return CustomEndpoint(entry.api, "openai", True)

    if entry.npm in _CATALOG_NON_OPENAI_NPM:
        # A known non-OpenAI wire surface Klea does not implement (e.g.
        # ``@ai-sdk/google``): leave the model string to LangChain rather than
        # guessing an OpenAI wire.  Everything else is assumed OpenAI-shaped
        # (``@ai-sdk/openai-compatible`` and vendor packages such as
        # ``@openrouter/ai-sdk-provider``), which is the catalog's default.
        logger.debug(
            f"Catalog provider {provider!r} uses unsupported npm {entry.npm!r}; "
            "leaving to LangChain"
        )
        return None

    resolved = resolve_custom_endpoint(entry.api)
    logger.debug(f"Catalog provider {provider!r} -> {resolved}")
    return resolved


def check_ollama_model(logger, model, exit=False):
    """Check if ollama model is available

    :param logger: logger instance
    :type logger: logging
    :param model: ollama model name
    :type model: str
    :param exit: if we should call sys.exit if check fails
    :type exit: bool
    :returns: None

    :throws ollama.ResponseError: if `model` is not available
    :throws ConnectionError: if cannot connect to an Ollama server

    """
    import ollama

    try:
        _ = ollama.show(model)
    except ollama.ResponseError:
        logger.error(f"Could not find ollama model: {model}")
        logger.error("Please ensure you have pulled the model")
        if exit:
            sys.exit(-1)
    except ConnectionError:
        logger.error("Could not connect to Ollama.")
        if exit:
            sys.exit(-1)


def _reject_lossy_answer(
    raw: str,
    result: object,
    original_exc: OutputParserException | None = None,
) -> None:
    """Reject a repair whose ``answer`` value was silently truncated.

    The repaired ``answer`` is compared with the raw JSON string span in the
    unrepaired text.  If the parsed value matches the raw span but the raw
    JSON string was not properly terminated (the next significant character
    is neither ``,`` nor ``}`` nor ``]``), the repair dropped content.

    Raises:
        OutputParserException: if a lossy/truncated answer is detected.
    """
    if not isinstance(result, dict):
        return
    answer = result.get("answer")
    if not isinstance(answer, str):
        return

    match = re.search(r'"answer"\s*:\s*"', raw)
    if match is None:
        return

    # Scan the JSON string, honouring backslash escapes, to its closing quote.
    i = match.end()
    span_start = i
    escaped = False
    while i < len(raw):
        ch = raw[i]
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == '"':
            break
        i += 1
    else:
        if original_exc is None:
            raise OutputParserException(
                "repair_json produced a lossy/truncated answer; refusing repair"
            )
        raise OutputParserException(
            "repair_json produced a lossy/truncated answer; refusing repair"
        ) from original_exc

    raw_value = raw[span_start:i]
    next_char = ""
    j = i + 1
    while j < len(raw) and raw[j].isspace():
        j += 1
    if j < len(raw):
        next_char = raw[j]

    if answer == raw_value and next_char not in ("", ",", "}", "]"):
        if original_exc is None:
            raise OutputParserException(
                "repair_json produced a lossy/truncated answer; refusing repair"
            )
        raise OutputParserException(
            "repair_json produced a lossy/truncated answer; refusing repair"
        ) from original_exc


def _repair_and_parse(
    raw: str,
    schema: type[BaseModel],
    parser,
    original_exc: OutputParserException,
):
    """Repair, re-parse and validate a malformed JSON answer.

    Raises:
        OutputParserException: if repair fails, validation fails, or the
            repair appears to have truncated the ``answer`` value.
    """
    from pydantic import ValidationError

    logger.debug(f"JSON parse failed; attempting repair. {raw = }")
    cleaned = repair_json(raw)
    logger.debug(f"{cleaned = }")
    if not cleaned.strip():
        logger.debug("repair_json produced no JSON; re-raising the parse error")
        raise original_exc

    try:
        result = parser.parse(cleaned)
    except OutputParserException:
        raise OutputParserException(
            f"repair_json produced unparseable JSON; original error: {original_exc}"
        ) from original_exc

    try:
        schema.model_validate(result)
    except ValidationError:
        raise OutputParserException(
            f"repair_json produced a schema-invalid result; original error: {original_exc}"
        ) from original_exc

    _reject_lossy_answer(raw, result, original_exc)
    return result


def parse_output_with_thought[TSchema: BaseModel](
    message: AIMessage, schema: type[TSchema]
) -> tuple[TSchema, str]:
    """Parse AI message with thought to a dict based on given schema"""
    # Lazy: JsonOutputParser pulls in langchain parsers
    from langchain_core.output_parsers import JsonOutputParser

    thought = ""
    answer = ""

    if isinstance(message.content, str):
        if "</think>" in message.content:
            splits = message.content.split("</think>")
            thought = splits[0].strip()
            answer = splits[1].strip()
        else:
            answer = message.content

        parser = JsonOutputParser()
        parser.pydantic_object = schema()
        try:
            result = parser.parse(answer)
        except OutputParserException as exc:
            result = _repair_and_parse(answer, schema, parser, exc)
        else:
            _reject_lossy_answer(answer, result, None)

    else:
        message.content = content_to_str(message.content)
        # Now a string -- re-run the string parsing above.
        if "</think>" in message.content:
            splits = message.content.split("</think>")
            thought = splits[0].strip()
            answer = splits[1].strip()
        else:
            answer = message.content

        parser = JsonOutputParser()
        parser.pydantic_object = schema()
        try:
            result = parser.parse(answer)
        except OutputParserException as exc:
            result = _repair_and_parse(answer, schema, parser, exc)
        else:
            _reject_lossy_answer(answer, result, None)

    logger.debug(f"{thought = }")
    logger.debug(f"{answer = }")

    return result, thought


def split_output_by_section(
    text: str, section_start_marker: str, section_end_marker: str | None = None
):
    """Split out thoughts and actual responses from AI responses"""
    if not text:
        logger.warning("Empty message.content. Nothing to do.")
        return "", ""

    if not section_start_marker:
        logger.warning("No starting marker. Nothing to do.")
        return "", ""

    if not section_end_marker:
        section_end_marker = None

    delimited, other = [], []

    # prepare pattern
    markers = [re.escape(section_start_marker)]
    if section_end_marker:
        markers.append(re.escape(section_end_marker))
    pattern = f"({'|'.join(markers)})"

    # split
    splits = re.split(pattern, text)

    # process splits
    # by default, we're outside the delimiters to begin with
    is_in = False

    # do we have both markers?
    found_start_marker = section_start_marker in text
    found_end_marker = section_end_marker in text if section_end_marker else False

    if not found_start_marker and not found_end_marker:
        logger.debug("No markers found. Nothing to do.")
        return "", text

    # end marker, but no start: we start inside the delimted region
    if found_end_marker and not found_start_marker:
        is_in = True

    for part in splits:
        if part == section_start_marker:
            is_in = True
        elif part == section_end_marker:
            is_in = False
        else:
            if is_in:
                delimited.append(part)
            else:
                other.append(part)

    delimited_text = "".join(delimited).strip()
    other_text = "".join(other).strip()

    # Add notes
    if found_start_marker and (section_end_marker and not found_end_marker):
        other_text += "\nNOTE: NO END MARKER FOUND"
    elif found_end_marker and not found_start_marker:
        other_text += "\nNOTE: NO START MARKER FOUND"

    return delimited_text, other_text


def content_to_str(
    content: str | list[dict | str] | None,
) -> str:
    """Normalise an ``AIMessage.content`` value to a plain string.

    AIMessage.content can be a plain string, a list of content blocks
    (when the LLM returns tool calls or structured output), or ``None``.
    This helper always returns a string suitable for downstream text
    processing (regex, ``in`` checks, prompt interpolation, etc.).

    :param content: The raw ``.content`` value from an AIMessage.
    :returns: A plain string.
    """
    if content is None:
        return ""
    if isinstance(content, list):
        return "".join(
            b.get("text", "") if isinstance(b, dict) else str(b) for b in content
        )
    return str(content)


def format_alert(text: str, level: str = "warning") -> str:
    """Wrap *text* as a GitHub-style markdown alert (e.g. ``> [!WARNING]``).

    Multi-line text is prefixed per line so the whole thing stays inside the
    blockquote.  Renderers with the markdown2 ``alerts`` extra (the NiceGUI
    speech bubbles) show it as a styled callout; others fall back to a plain
    blockquote.

    :param text: Alert body text
    :param level: Alert level (note, tip, important, warning, caution)
    :returns: Markdown alert blockquote
    """
    body = text.strip().replace("\n", "\n> ")
    return f"> [!{level.upper()}]\n> {body}"


def prompt_value_to_messages(prompt: PromptValue) -> list[dict]:
    """Convert a ``PromptValue`` to a clean list of message dicts.

    Each dict has ``role`` and ``content`` keys, suitable for JSON
    serialisation in the inspector debug panel.

    :param prompt: The LangChain ``PromptValue`` (filled, variables
        already substituted).
    :returns: A list of ``{"role": "...", "content": "..."}`` dicts.
    """
    return [
        {"role": msg.type, "content": content_to_str(msg.content)}
        for msg in prompt.to_messages()
    ]


def extract_llm_output_content(output: AIMessage | dict) -> str:
    """Extract plain-text content from an LLM output.

    Handles both ``AIMessage`` (non-structured output) and
    ``dict`` (structured output with ``raw`` / ``parsed`` keys):

    * ``AIMessage`` -- returns ``content_to_str(message.content)``.
    * ``dict`` -- extracts the ``raw`` ``AIMessage`` from a structured
      output response and returns its content; falls back to
      ``output["parsed"]`` and finally ``str(output)``.

    :param output: The raw output from ``llm.invoke()``.
    :returns: A plain-text string.
    """
    if isinstance(output, AIMessage):
        return content_to_str(output.content)
    if isinstance(output, dict):
        raw = output.get("raw")
        if isinstance(raw, AIMessage):
            return content_to_str(raw.content)
        parsed = output.get("parsed")
        if parsed is not None:
            return str(parsed)
    return str(output)


def is_output_truncated(output: AIMessage | dict[str, Any]) -> bool:
    """Return True if an LLM output was truncated by the max-token limit.

    Providers signal truncation via ``finish_reason == "length"`` on the
    message metadata.  Handles both plain ``AIMessage`` outputs and
    structured-output dicts (``{"raw": AIMessage, ...}``), and the
    list-form ``finish_reason`` some providers return.

    :param output: The raw output from ``llm.invoke()``.
    :returns: True when the model stopped because it hit the output cap.
    """
    if isinstance(output, dict):
        raw = output.get("raw")
        if isinstance(raw, AIMessage):
            output = raw
    if not isinstance(output, AIMessage):
        return False
    metadata = output.response_metadata or {}
    finish_reason = metadata.get("finish_reason")
    if isinstance(finish_reason, list):
        finish_reason = finish_reason[-1] if finish_reason else None
    return str(finish_reason).lower() == "length"


def is_output_empty(output: AIMessage | dict[str, Any]) -> bool:
    """Return True if an LLM output carries no usable text content.

    Some providers (notably HuggingFace) intermittently return a successful
    response with blank content.  Handles both plain ``AIMessage`` outputs
    and structured-output dicts (``{"raw": AIMessage, "parsed": ...}``); for
    the structured form the ``raw`` message is inspected, so a blank raw
    response is flagged even when the parser produced an all-default
    instance.

    :param output: The raw output from ``llm.invoke()``.
    :returns: True when the output has no non-whitespace text.
    """
    if isinstance(output, dict):
        raw = output.get("raw")
        if isinstance(raw, AIMessage):
            return not content_to_str(raw.content).strip()
        # No raw message to inspect: empty unless the parser still produced
        # a non-None structured result.
        return output.get("parsed") is None
    if isinstance(output, AIMessage):
        return not content_to_str(output.content).strip()
    return False


def is_empty_structured_parse_error(exc: BaseException) -> bool:
    """Return True if *exc* is a structured-output parse error on blank text.

    On the structured path, ``with_structured_output(...).ainvoke`` **raises**
    :class:`OutputParserException` for a blank model response instead of
    returning a dict, so :func:`is_output_empty` never sees it and the
    empty-response retry in ``BaseLLMNode._invoke_with_retries`` is skipped.
    LangChain's parsers phrase the failure as ``"Invalid json output: ..."``
    followed by the (here empty) raw text, so match that shape rather than
    treating every parser error as retryable: a non-empty invalid payload is
    a real schema mismatch that should not be retried.

    :param exc: The exception raised by the structured-output invoke.
    :returns: True when the parser failed because the response was blank.
    """
    if not isinstance(exc, OutputParserException):
        return False
    text = str(exc)
    marker = "invalid json output:"
    lower = text.lower()
    if marker not in lower:
        return False
    payload = text[lower.index(marker) + len(marker) :]
    # Strip the LangChain troubleshooting URL/whitespace before judging.
    payload = re.split(
        r"for troubleshooting", payload, maxsplit=1, flags=re.IGNORECASE
    )[0]
    return not payload.strip()


def _exception_chain_has_status(exc: BaseException, status: int) -> bool:
    """Return True if *exc* or a cause carries the given HTTP status code.

    SDK exceptions expose the code as ``status_code`` and/or on their
    ``response``; walking the ``__cause__`` / ``__context__`` chain covers
    wrappers that hide the original status.

    :param exc: The exception to inspect.
    :param status: The HTTP status code to look for.
    :returns: True when the code appears anywhere in the cause chain.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "status_code", None) == status:
            return True
        if getattr(getattr(current, "response", None), "status_code", None) == status:
            return True
        current = current.__cause__ or current.__context__
    return False


def is_structured_output_failure(exc: BaseException) -> bool:
    """Return True if *exc* means the structured call produced no usable output.

    The structured path (``with_structured_output(...).ainvoke``) can fail in
    ways the plain invoke cannot: the provider rejects the ``response_format``
    parameter, or the model returns content that does not satisfy the schema.
    Some SDKs surface the latter as a pydantic :class:`ValidationError` (the
    OpenAI client validates JSON inside its own parser) rather than a LangChain
    parser error, so both types are treated as a structured failure.

    Detection is by exception type wherever possible, so a provider's new error
    wording does not need a new pattern; the message-classified cases are
    :data:`~klea_utils.errors.LLMInvocationErrorCategory.STRUCTURED_OUTPUT_REJECTED`
    (parameter refusal), which has no distinct exception type, and any HTTP
    400 from the structured call.  The latter covers OpenAI-compatible
    gateways that return a bare 400 (e.g. only ``{"model": ...}``) when an
    upstream cannot process the parameter, leaving the SDK message as just
    ``"Error code: 400"``.  It is a per-call fallback only: because the same
    status also covers unrelated bad requests, it must not populate the
    capability cache.

    Empty responses are deliberately included: the caller decides whether to
    retry them on the structured path or fall back to plain.

    :param exc: Exception raised by the structured invoke.
    :returns: True when the structured call should give way to a plain invoke.
    """
    if isinstance(exc, (ValidationError, OutputParserException, json.JSONDecodeError)):
        return True
    if _exception_chain_has_status(exc, 400):
        return True
    return (
        classify_llm_invocation_error(exc)
        is LLMInvocationErrorCategory.STRUCTURED_OUTPUT_REJECTED
    )


#: Process-local negative cache of ``(provider, model, base_url)`` triples
#: whose endpoint has been seen refusing structured output.  Populated only
#: from a stable :func:`is_structured_capability_rejection` (see there): a
#: per-response schema parse failure must never disable structured output for
#: later calls.  Deliberately in-memory only -- a persisted negative could go
#: stale if a deployment later adds ``response_format`` support, and one
#: re-probe per process is cheap.
_STRUCTURED_UNSUPPORTED: set[tuple[str, str, str | None]] = set()


def _structured_output_cache_key(
    provider: str, model: str, base_url: str | None
) -> tuple[str, str, str | None]:
    """Normalize a structured-output capability cache key.

    ``openai``-shaped deployments can share a provider and model name while
    pointing at different ``base_url``\\ s with different capabilities, so the
    endpoint is part of the identity.  Values are trimmed and lower-cased so
    trivially different spellings share an entry.
    """
    return (
        provider.strip().lower(),
        model.strip().lower(),
        base_url.rstrip("/") if base_url else None,
    )


def structured_output_known_unsupported(
    provider: str, model: str, base_url: str | None = None
) -> bool:
    """Return True if this endpoint was seen refusing structured output.

    Consulted before building ``with_structured_output`` so a rejecting
    endpoint is not re-probed on every node call.  A miss (``False``) may
    still reject -- the first attempt for a key always probes.

    :param provider: Resolved ``model_provider`` (e.g. ``"openai"``).
    :param model: Resolved model identifier.
    :param base_url: Endpoint base URL, when one applies.
    :returns: True when the key is known to reject ``response_format``.
    """
    return _structured_output_cache_key(provider, model, base_url) in (
        _STRUCTURED_UNSUPPORTED
    )


def mark_structured_output_unsupported(
    provider: str, model: str, base_url: str | None = None
) -> None:
    """Record a stable capability rejection for the process lifetime.

    :param provider: Resolved ``model_provider``.
    :param model: Resolved model identifier.
    :param base_url: Endpoint base URL, when one applies.
    """
    key = _structured_output_cache_key(provider, model, base_url)
    if key not in _STRUCTURED_UNSUPPORTED:
        _STRUCTURED_UNSUPPORTED.add(key)
        logger.info(
            "Structured output unsupported for provider %r model %r (base_url=%r); "
            "using prompt-based output for the rest of this process",
            provider,
            model,
            base_url,
        )


def clear_structured_output_cache() -> None:
    """Clear the process-local structured-output capability cache (tests)."""
    _STRUCTURED_UNSUPPORTED.clear()


def get_token_limit_param(provider: str) -> str:
    """Return the max-output token parameter name for a provider.

    Providers disagree on the parameter name for the maximum number of
    output tokens: Ollama uses ``num_predict``, while HuggingFace's
    ``ChatHuggingFace`` (which internally maps it to ``max_new_tokens``)
    and other OpenAI-compatible providers all use ``max_tokens``.

    .. note:: Known benign warning

       When Klea resolves ``max_tokens`` for HuggingFace, the inner
       ``HuggingFaceEndpoint`` constructed by ``ChatHuggingFace.from_model_id``
       (which declares ``max_new_tokens``, not ``max_tokens``) logs
       ``WARNING! max_tokens is not default parameter`` and shuffles it
       into ``model_kwargs``.  This is a false positive: the limit is still
       delivered correctly as ``max_tokens`` to ``InferenceClient.chat_completion``
       via the outer ``ChatHuggingFace``, which is the parameter the
       HuggingFace Inference API actually accepts.  Do not "fix" it by
       switching to ``max_new_tokens`` here.

    :param provider: Klea provider id (``huggingface``, ``ollama``, ...)
    :returns: The token parameter name to send in the invoke config.
    """
    if provider == "ollama":
        return "num_predict"
    return "max_tokens"


#: Fallback max output tokens used when no node/role default provides a value.
#:
#: Deliberately generous: reasoning models spend most of the completion budget
#: on hidden reasoning tokens, so a small cap truncates even tiny structured
#: payloads and forces a slow grow-ladder retry.  The value is a ceiling, not a
#: target, and is clamped per model by :func:`resolve_output_token_limit`
#: (catalog output limit and context headroom), so a large default is safe for
#: small models too.  HuggingFace is the exception: its total-budget accounting
#: makes a large reservation trigger usage limits, so it keeps the smaller
#: :data:`HUGGINGFACE_MAX_OUTPUT_TOKENS` default and relies on retries.
DEFAULT_MAX_OUTPUT_TOKENS = 32768

#: Conservative HuggingFace default.  HuggingFace-style providers account the
#: reserved output window against the context and rate-limit large
#: reservations, so keep the first attempt small and let the grow-ladder
#: handle a genuinely truncated completion.
HUGGINGFACE_MAX_OUTPUT_TOKENS = 16384

#: Built-in per-role max output token defaults.  Nodes may override these
#: with the generic ``max_output_tokens`` key in ``model_defaults``, and
#: admins may override them per provider via the ``providers`` config
#: section.
#:
#: ``guard`` stays small: a safety classifier emits a one-word verdict, so
#: there is no reason to reserve a large window.  Every other role gets the
#: generous default so reasoning models do not truncate (and therefore do not
#: pay a retry round-trip).
_ROLE_MAX_OUTPUT_TOKENS: dict[str, int] = {
    "chat": DEFAULT_MAX_OUTPUT_TOKENS,
    "plan": DEFAULT_MAX_OUTPUT_TOKENS,
    "tool_picker": DEFAULT_MAX_OUTPUT_TOKENS,
    "guard": 2048,
}

#: HuggingFace per-role overrides; roles absent here use
#: :data:`HUGGINGFACE_MAX_OUTPUT_TOKENS` (or :data:`_ROLE_MAX_OUTPUT_TOKENS`
#: where that is smaller, e.g. ``guard``).
_HF_ROLE_MAX_OUTPUT_TOKENS: dict[str, int] = {
    "chat": HUGGINGFACE_MAX_OUTPUT_TOKENS,
    "plan": HUGGINGFACE_MAX_OUTPUT_TOKENS,
    "tool_picker": HUGGINGFACE_MAX_OUTPUT_TOKENS,
    "guard": 2048,
}


def _default_output_tokens(provider: str, role: str | None) -> int:
    """Return the built-in max-output default for *provider* and *role*.

    Non-HuggingFace providers get the generous default (larger requests do not
    trigger their rate limits), while HuggingFace keeps the conservative
    default because its total-budget accounting penalises large reservations.

    :param provider: Klea provider id.
    :param role: Model role, or ``None``.
    :returns: The fallback token count.
    """
    if provider == "huggingface":
        role_defaults = _HF_ROLE_MAX_OUTPUT_TOKENS
        fallback = HUGGINGFACE_MAX_OUTPUT_TOKENS
    else:
        role_defaults = _ROLE_MAX_OUTPUT_TOKENS
        fallback = DEFAULT_MAX_OUTPUT_TOKENS
    return role_defaults.get(role or "", fallback)


#: The three max-output token parameter names used across providers.
_TOKEN_PARAMS = ("max_tokens", "max_new_tokens", "num_predict")


#: Safety factor applied on top of the char-based token estimate so the
#: reserved output window keeps headroom for tokenizer variance: the
#: ``~4 chars/token`` rule can undercount the real token count (e.g. 9736
#: chars estimate 2434 tokens while the server tokenizes 2435), which
#: pushes input + output one token over the model's context window and
#: fails the request.
INPUT_TOKEN_ESTIMATE_SAFETY_FACTOR = 1.05


def estimate_input_tokens(input_chars: int) -> int:
    """Conservative token estimate for a prompt's character count.

    Used to keep the reserved output window within a model's total budget
    (input + output <= context).  ~4 characters per token is a reasonable
    average for mixed English/code text; an exact count would require
    provider-specific tokenizers.  The estimate is deliberately inflated
    by :data:`INPUT_TOKEN_ESTIMATE_SAFETY_FACTOR` (rounded up) so a
    tokenizer that counts more tokens than the average never pushes the
    request over the context window.

    :param input_chars: Number of characters in the prompt.
    :returns: Conservative estimated token count.
    """
    return math.ceil(input_chars / 4 * INPUT_TOKEN_ESTIMATE_SAFETY_FACTOR)


def resolve_output_token_limit(
    overrides: dict[str, Any],
    provider: str,
    role: str | None = None,
    input_chars: int | None = None,
    *,
    use_endpoint: bool = False,
) -> None:
    """Ensure a bounded max-output token param is set in *overrides*.

    HuggingFace-style providers apply a *total budget*: the reserved
    output window (``max_new_tokens``) is accounted against the model's
    context window alongside the input, and an unset value makes them
    reserve the entire remaining window (causing spurious usage limits
    and rate limiting).  This helper guarantees a finite, clamped value.

    Resolution precedence:

    1. An explicit provider token param (``max_tokens`` /
       ``max_new_tokens`` / ``num_predict``) already present in
       ``overrides`` (user/node/role value).
    2. The generic ``max_output_tokens`` key (provider-agnostic count).
    3. The built-in per-role fallback for *role* and *provider*: non-HF
       providers get the generous :data:`DEFAULT_MAX_OUTPUT_TOKENS`;
       HuggingFace gets the conservative
       :data:`HUGGINGFACE_MAX_OUTPUT_TOKENS` because large reservations
       count against its total budget and trigger usage limits.

    The resolved value is clamped to ``min(value, catalog limit.output)``
    and, when the catalog exposes a context window and *input_chars* is
    given, to the remaining budget (``context - estimated input tokens``)
    so HuggingFace's total-budget check is never exceeded.

    The *context* source depends on *use_endpoint*: for endpoints with a
    known ``base_url`` (custom OpenAI-compatible endpoints, or a native
    provider endpoint resolved via :func:`resolve_langchain_endpoint`),
    ``max_model_len`` from the live ``/models`` probe is authoritative
    (models.dev's values are per-deployment and may under-report).  The
    normal (non-retry) path passes ``use_endpoint=False`` so it stays on
    the fast, offline models.dev value -- its purpose is only to produce a
    finite budget (mainly for the HuggingFace whole-window reservation),
    not an exact cap.  The retry path passes ``use_endpoint=True`` to
    clamp against the real server context, falling back to models.dev when
    the endpoint probe fails.  The ``output`` clamp always uses models.dev
    (the endpoint exposes no separate output cap).

    :param overrides: The merged ``configurable`` dict to update in place.
    :param provider: Klea provider id (``huggingface``, ``ollama``, ...).
    :param role: Model role (e.g. ``"chat"``), used for the built-in
        per-role, per-provider fallback.
    :param input_chars: Character count of the prompt, to bound the output
        within the total budget.
    :param use_endpoint: When True, prefer the live endpoint's
        ``max_model_len`` as the context source, falling back to models.dev.
        When False (default), use models.dev only and never query the
        endpoint.
    """
    token_param = get_token_limit_param(provider)

    # Resolve the configured value, preferring an explicit provider-specific
    # token param over the generic provider-agnostic key.
    value: int | None = None
    for param in _TOKEN_PARAMS:
        if param in overrides:
            value = overrides[param]
            break
    if value is None:
        value = overrides.get("max_output_tokens")
    if value is None:
        value = _default_output_tokens(provider, role)
    try:
        value = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        logger.warning(f"Invalid token limit {value!r}: {exc}, using fallback")
        value = _default_output_tokens(provider, role)

    # Clamp to the model's output limit and total budget, if known.
    # models.dev's limits are per-deployment config and may under-report a
    # specific server's real context window, so on the retry path
    # (use_endpoint=True) we prefer the live endpoint's max_model_len and
    # fall back to models.dev.  The normal path (use_endpoint=False) uses
    # models.dev only -- no endpoint query -- since its purpose is just to
    # produce a finite budget (mainly the HuggingFace whole-window
    # reservation), not an exact cap.
    limits = None
    if use_endpoint and overrides.get("base_url"):
        limits = probe_endpoint_model_limits(
            provider,
            overrides.get("model", ""),
            overrides.get("base_url"),
            overrides.get("api_key"),
        )
    if limits is None:
        limits = get_catalog_model_limits(provider, overrides.get("model", ""))
    if limits and limits.output:
        value = min(value, limits.output)
    if limits and limits.context and input_chars is not None:
        headroom = limits.context - estimate_input_tokens(input_chars)
        if headroom > 0:
            value = min(value, headroom)

    # Remove the generic and any stale token params; set the provider one.
    overrides.pop("max_output_tokens", None)
    for param in _TOKEN_PARAMS:
        overrides.pop(param, None)
    overrides[token_param] = value
    logger.debug(
        f"Resolved {token_param = } for {provider = } {role = }: "
        f"{value = } (input_chars = {input_chars})"
    )


def check_model_works(model, timeout=30, retries=5):
    """Check if a model works since it is not tested when loaded"""
    assert timeout >= 0

    # Pick the right token-limit param for the provider so we keep the health
    # check cheap without triggering warnings about unknown kwargs.
    llm_type = getattr(model, "_llm_type", "")
    if "huggingface" in llm_type:
        provider = "huggingface"
    elif "ollama" in llm_type:
        provider = "ollama"
    else:
        provider = "openai"
    token_param = get_token_limit_param(provider)

    configurable = {token_param: 5}

    # One-shot probe for response_format/json_schema support.  A transient
    # failure here is harmless  ---  we just fall back to prompt-based structured
    # output (already in _get_system_prompt).  Every model will pass the plain
    # ping retry loop below even if this probe fails.
    try:
        from pydantic import BaseModel

        class _ProbeSchema(BaseModel):
            answer: str

        probe = model.with_structured_output(
            _ProbeSchema, method="json_schema", include_raw=False
        )
        probe.invoke(
            "ping",
            config={"timeout": timeout, "configurable": configurable},
        )
        model._supports_structured_output = True
        logger.info("Model supports structured output")
    except Exception:  # noqa: BLE001
        model._supports_structured_output = False

    for attempt in range(retries):
        logger.info(f"Checking model. Attempt #{attempt + 1}/{retries}")
        try:
            result = model.invoke(
                "ping",
                config={
                    "timeout": timeout,
                    "configurable": configurable,
                },
            )
            logger.info(f"Model available (attempt {attempt + 1}/{retries}): {result}")
            return True, f"Model available (attempt {attempt + 1}/{retries})"
        except StopIteration as e:
            return (
                False,
                f"{e.__class__.__name__}: check if any inference providers are available for the selected model",
            )
        except Exception as e:  # noqa: BLE001
            error_msg = f"{e.__class__.__name__}: {e.__str__()}"
            logger.warning(
                f"Attempt #{attempt + 1}/{retries}: model unavailable: {error_msg}"
            )
            if attempt < retries - 1:
                time.sleep(2**attempt)
            else:
                logger.error(f"Model unavailable after {retries} attempts: {error_msg}")
                return (
                    False,
                    f"Model unavailable after {retries} attempts: {error_msg}",
                )

    return False, "Unknown error"


def setup_embedding(model_name_full, logger):
    # Lazy: init_embeddings and HuggingFaceEndpointEmbeddings pull in
    # langchain provider packages that may not be installed
    from langchain.embeddings import init_embeddings

    parsed = parse_model_name(model_name_full)

    if parsed.provider == "custom":
        logger.debug(
            "Using openai-compatible embedding model %s at endpoint %s",
            parsed.model_name,
            parsed.suffix,
        )
        model_var = init_embeddings(
            parsed.model_name,
            provider="openai",
            base_url=parsed.suffix,
        )
    elif parsed.provider == HUGGINGFACE_PROVIDER:
        # "local" suffix -> HuggingFaceEmbeddings (local sentence-transformers).
        # Any other suffix (or none) -> HuggingFaceEndpointEmbeddings (hosted
        # Inference Providers API).
        hf_backend = resolve_huggingface_backend(parsed.model_name, parsed.suffix)
        if hf_backend.backend == "pipeline":
            logger.debug(
                "Using huggingface local embedding model: %s",
                parsed.model_name,
            )
            from langchain_huggingface import HuggingFaceEmbeddings

            model_var = HuggingFaceEmbeddings(model_name=parsed.model_name)
        else:
            provider = hf_backend.kwargs["provider"]
            logger.debug(
                "Using huggingface endpoint embedding model: %s (provider: %s)",
                hf_backend.model_id,
                provider,
            )
            from langchain_huggingface import HuggingFaceEndpointEmbeddings

            model_var = HuggingFaceEndpointEmbeddings(
                model=hf_backend.model_id,
                provider=provider,
                task="feature-extraction",
            )
    else:
        logger.debug("Using embedding model: %s", model_name_full)
        if parsed.provider == "ollama":
            check_ollama_model(logger, parsed.model_name)
        model_var = init_embeddings(model_name_full)

    assert model_var
    logger.info(f"Using embedding model: {model_name_full}")
    return model_var


#: Tolerant patterns for "the prompt/context does not fit" errors.  Based on
#: the error strings seen from OpenAI-compatible, HuggingFace, and vLLM
#: providers (and informed by opencode's ``provider-error.ts``).  Patterns
#: are matched case-insensitively over the whole exception message.
_CONTEXT_OVERFLOW_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"context[ _-]*length[ _-]*exceed", re.IGNORECASE),
    re.compile(r"context[ _-]*window[ _-]*exceed", re.IGNORECASE),
    re.compile(r"context_length_exceeded", re.IGNORECASE),
    re.compile(r"prompt is too long", re.IGNORECASE),
    re.compile(r"input is too long", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"token limit exceeded", re.IGNORECASE),
    re.compile(r"exceed[s]? the limit of \d+", re.IGNORECASE),
    re.compile(r"maximum context length", re.IGNORECASE),
    re.compile(r"maximum length is \d+", re.IGNORECASE),
    re.compile(r"must be <= \d+ tokens", re.IGNORECASE),
    re.compile(r"requested token count", re.IGNORECASE),
]

#: Tolerant patterns for "the model stopped because it hit the output
#: token cap" errors.  Providers report this either as a returned message
#: with ``finish_reason == "length"`` (handled by :func:`is_output_truncated`)
#: or as a raised exception (e.g. the OpenAI SDK's
#: ``LengthFinishReasonError`` on the streaming/structured-output path).
_LENGTH_TRUNCATION_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"length limit was reached", re.IGNORECASE),
    re.compile(r"finish[_ -]?reason[^\n]*length", re.IGNORECASE),
    re.compile(r"length[^\n]*finish[_ -]?reason", re.IGNORECASE),
    re.compile(r"output truncated", re.IGNORECASE),
]

#: Tolerant patterns for rate-limit / quota errors.
_RATE_LIMIT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b429\b", re.IGNORECASE),
    re.compile(r"rate[ _-]*limit", re.IGNORECASE),
    re.compile(r"rate_limit_exceeded", re.IGNORECASE),
    re.compile(r"too many requests", re.IGNORECASE),
    re.compile(r"quota", re.IGNORECASE),
    re.compile(r"usage limit", re.IGNORECASE),
]

#: Tolerant patterns for authentication / authorisation failures.
_AUTH_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b401\b", re.IGNORECASE),
    re.compile(r"\b403\b", re.IGNORECASE),
    re.compile(r"unauthori[sz]ed", re.IGNORECASE),
    re.compile(r"invalid api key", re.IGNORECASE),
    re.compile(r"incorrect api key", re.IGNORECASE),
    re.compile(r"api key.*must be set", re.IGNORECASE),
    re.compile(r"authentication", re.IGNORECASE),
    re.compile(r"authorization", re.IGNORECASE),
    re.compile(r"forbidden", re.IGNORECASE),
]

#: Tolerant patterns for "model does not exist" errors.
_MODEL_NOT_FOUND_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\b404\b", re.IGNORECASE),
    re.compile(r"model[ _-]*not[ _-]*found", re.IGNORECASE),
    re.compile(r"does not exist", re.IGNORECASE),
    re.compile(r"model.*not found", re.IGNORECASE),
    re.compile(r"not found", re.IGNORECASE),
    re.compile(r"a valid model was not found", re.IGNORECASE),
]

#: Tolerant patterns for timeout errors.
_TIMEOUT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"timeout", re.IGNORECASE),
    re.compile(r"timed out", re.IGNORECASE),
]

#: Tolerant patterns for providers rejecting the structured-output
#: ``response_format`` / ``json_schema`` parameter.  Fall back to
#: prompt-based structured output when these match.
_STRUCTURED_OUTPUT_REJECTED_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"response_format", re.IGNORECASE),
    re.compile(r"json_schema", re.IGNORECASE),
    re.compile(r"structured output", re.IGNORECASE),
    re.compile(r"\b400\b[^\n]*invalid_request_error", re.IGNORECASE),
]

#: Strict subset of :data:`_STRUCTURED_OUTPUT_REJECTED_PATTERNS` naming the
#: structured-output parameter itself.  Only these indicate a *stable
#: capability gap* of the deployment, so only these may populate the
#: process-local capability cache.  The generic
#: ``400 invalid_request_error`` pattern is intentionally excluded: it can
#: also match an unrelated bad request (e.g. an unsupported sampling
#: parameter), and caching that would silently disable structured output.
_STRUCTURED_OUTPUT_CAPABILITY_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"response_format", re.IGNORECASE),
    re.compile(r"json_schema", re.IGNORECASE),
    re.compile(r"structured output", re.IGNORECASE),
]


def _flatten_exception_messages(exc: BaseException) -> list[str]:
    """Collect the message from an exception and its cause chain.

    LangChain and httpx wrap underlying provider errors, so a bare
    ``str(exc)`` may miss the informative inner message.  This walks the
    ``__cause__`` / ``__context__`` chain and returns all messages.

    :param exc: The exception to flatten.
    :returns: A list of message strings, outermost first.
    """
    messages: list[str] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        messages.append(str(current))
        current = current.__cause__ or current.__context__
    return messages


def _exception_chain_has_timeout(exc: BaseException) -> bool:
    """Return True when *exc* or a cause is a timeout by type or class name.

    Message heuristics miss timeouts whose text carries no "timeout" token
    (for example ``langchain_openai``'s ``StreamChunkTimeoutError``), so the
    exception type and class name are checked along the cause chain too.

    :param exc: The exception to inspect.
    :returns: True when a timeout exception is present in the chain.
    """
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, TimeoutError) or (
            "timeout" in type(current).__name__.lower()
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _matches_any(patterns: list[re.Pattern[str]], text: str) -> bool:
    """Return True if any pattern matches anywhere in *text*."""
    return any(p.search(text) for p in patterns)


def classify_llm_invocation_error(exc: BaseException) -> LLMInvocationErrorCategory:
    """Classify an LLM invocation exception into a category.

    Providers report failures inconsistently, so this uses tolerant regex
    matching over the exception message and its cause chain.  Categories
    are checked in order of specificity (context overflow first), so a
    message matching several heuristics lands in the most actionable
    bucket.

    :param exc: The exception raised by an LLM invocation.
    :returns: The best-effort :class:`klea_utils.errors.LLMInvocationErrorCategory`.
    """
    text = "\n".join(_flatten_exception_messages(exc))

    if _matches_any(_CONTEXT_OVERFLOW_PATTERNS, text):
        return LLMInvocationErrorCategory.CONTEXT_OVERFLOW
    if _matches_any(_LENGTH_TRUNCATION_PATTERNS, text):
        return LLMInvocationErrorCategory.LENGTH_TRUNCATION
    if _matches_any(_RATE_LIMIT_PATTERNS, text):
        return LLMInvocationErrorCategory.RATE_LIMITED
    if _matches_any(_AUTH_PATTERNS, text):
        return LLMInvocationErrorCategory.AUTH_FAILED
    if _matches_any(_MODEL_NOT_FOUND_PATTERNS, text):
        return LLMInvocationErrorCategory.MODEL_NOT_FOUND
    if _matches_any(_TIMEOUT_PATTERNS, text) or _exception_chain_has_timeout(exc):
        return LLMInvocationErrorCategory.TIMEOUT
    if _matches_any(_STRUCTURED_OUTPUT_REJECTED_PATTERNS, text):
        return LLMInvocationErrorCategory.STRUCTURED_OUTPUT_REJECTED
    return LLMInvocationErrorCategory.UNKNOWN


def is_structured_capability_rejection(exc: BaseException) -> bool:
    """Return True if *exc* is a stable capability rejection of structured output.

    Stricter than the ``STRUCTURED_OUTPUT_REJECTED`` category returned by
    :func:`classify_llm_invocation_error`: only messages naming
    ``response_format`` / ``json_schema`` / ``structured output`` qualify.  The
    category's generic ``400 invalid_request_error`` pattern is excluded so an
    unrelated bad request cannot poison the capability cache.

    :param exc: The exception raised by the structured invoke.
    :returns: True when the endpoint will keep refusing the parameter.
    """
    return _matches_any(
        _STRUCTURED_OUTPUT_CAPABILITY_PATTERNS,
        "\n".join(_flatten_exception_messages(exc)),
    )


# Extra fields accepted by provider model constructors that are not part
# of the Pydantic model class (e.g. kwargs passed to a factory method).
_PROVIDER_EXTRA_FIELDS: dict[str, set[str]] = {
    # ChatHuggingFace.from_model_id() accepts backend, provider, etc.
    # which flow through to HuggingFaceEndpoint but are not fields on
    # ChatHuggingFace itself.  The hosted endpoint authenticates with
    # ``huggingfacehub_api_token`` (mapped from the generic ``api_key``),
    # so it must survive provider field filtering too - otherwise the
    # token is stripped and the ``auto``/provider backend rejects the call.
    "huggingface": {"backend", "provider", "huggingfacehub_api_token"},
}


def get_provider_allowed_fields(provider: str) -> set[str]:
    """Return the set of init-param names accepted by a given provider's model class.

    Uses LangChain's internal provider registry to look up the Pydantic
    model class and introspect its fields (including aliases so that
    both ``api_key`` and ``openai_api_key`` pass through).

    Falls back to an empty set if the provider is not registered in
    LangChain's built-in providers.  Raises ``ImportError`` if the
    provider's integration package is not installed  ---  callers should
    handle this at configuration time, not silently fall through.

    The caller should always include ``{"model", "model_provider"}`` on
    top of the returned set since those are consumed by
    ``_ConfigurableModel`` before reaching the model constructor.
    """
    from langchain.chat_models.base import _get_chat_model_creator

    try:
        creator = _get_chat_model_creator(provider)
    except ValueError:
        # Provider not in LangChain's built-in registry  ---  not an error,
        # the caller will include model/model_provider which is sufficient.
        return set()

    cls = getattr(creator, "keywords", {}).get("cls")
    if cls is None:
        return set()

    fields: set[str] = set()
    for name, field in cls.model_fields.items():
        fields.add(name)
        if field.alias:
            fields.add(field.alias)
    return fields | _PROVIDER_EXTRA_FIELDS.get(provider, set())


def create_configurable_model(logger: logging.Logger):
    """Set up a configurable chat model.

    Creates a ``_ConfigurableModel`` with no default model.  Model,
    provider, and all other parameters (``base_url``, ``api_key``,
    ``temperature``, etc.) are specified per-invoke via the
    ``config["configurable"]`` dict passed to ``ainvoke()``.

    This enables runtime model switching  ---  each ``ainvoke()`` call
    creates a fresh underlying model instance for the given provider,
    so there is no stale configuration leakage between calls.

    The lookup function ``check_model_works`` is deliberately **not**
    called here  ---  we prefer a "leap before you look" approach so that
    startup is fast and model availability is checked only at query time.
    """
    from langchain.chat_models import init_chat_model

    model_var = init_chat_model(
        model=None,
        configurable_fields="any",
    )
    logger.info("Configurable chat model created (provider/model set per invoke)")

    return model_var


# ---------------------------------------------------------------------------
# Provider request headers
# ---------------------------------------------------------------------------
# Klea identifies itself to OpenAI-compatible inference endpoints with its own
# User-Agent, and sends a stable per-conversation session header to
# opencode-hosted endpoints so the backend can optimise routing and prompt
# caching.  Provider specifics live behind one hook so call sites stay clean.

#: Host suffix for opencode-hosted OpenAI-compatible endpoints.  These accept
#: an ``x-opencode-session`` header carrying the conversation/session id.
_OPENCODE_HOST_SUFFIX = "opencode.ai"


def resolve_user_agent(prefix: str) -> str:
    """Return ``<prefix>/<version>`` for the running application.

    Mirrors ``web_fetch.honest_user_agent``: the version is read from the
    installed distribution named *prefix* (``importlib.metadata`` normalises
    separators, so the graph name doubles as the distribution name --
    ``klea-agent`` -> ``klea_agent``) and falls back to ``dev`` when metadata
    is unavailable (e.g. an uninstalled checkout).

    :param prefix: Application name, e.g. ``"klea-agent"``.
    :returns: The User-Agent string, e.g. ``"klea-agent/0.0.1"``.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        version_str = version(prefix)
    except PackageNotFoundError:
        version_str = ""
    return f"{prefix}/{version_str or 'dev'}"


def _is_opencode_endpoint(base_url: str | None) -> bool:
    """Return ``True`` when *base_url* points at an opencode-hosted endpoint."""
    if not base_url:
        return False
    from urllib.parse import urlparse

    host = (urlparse(base_url).hostname or "").lower()
    return host == _OPENCODE_HOST_SUFFIX or host.endswith("." + _OPENCODE_HOST_SUFFIX)


def _default_request_headers(
    base_url: str | None, session_id: str | None, user_agent: str
) -> dict[str, str]:
    """Default request headers for chat providers (OpenAI, Anthropic).

    Identifies Klea with a User-Agent and, for opencode-hosted endpoints,
    sends the per-conversation ``x-opencode-session`` header so the backend can
    optimise routing and prompt caching.
    """
    headers: dict[str, str] = {}
    if user_agent:
        headers["User-Agent"] = user_agent
    if session_id and _is_opencode_endpoint(base_url):
        headers["x-opencode-session"] = session_id
    return headers


#: Per-provider request-header builders.  ``custom`` endpoints resolve to the
#: ``openai`` or ``anthropic`` provider in ``build_config`` (see
#: :func:`resolve_custom_endpoint`) and both share the default builder.  Add a
#: provider here (rather than branching in ``build_config``) if another
#: integration needs its own headers.
_PROVIDER_HEADER_BUILDERS: dict[str, Callable[..., dict[str, str]]] = {
    "openai": _default_request_headers,
    "anthropic": _default_request_headers,
}


def apply_provider_overrides(
    overrides: dict[str, Any],
    *,
    session_id: str | None = None,
    user_agent: str = "",
) -> None:
    """Add provider-specific request headers to a configurable dict (in place).

    Called once at the end of :meth:`LLMModel.build_config`.  Only providers
    with a registered builder are affected; any ``default_headers`` already in
    *overrides* win over ours.

    :param overrides: The merged ``config["configurable"]`` dict.
    :param session_id: Per-conversation session id (LangGraph ``thread_id``).
    :param user_agent: Klea User-Agent (see :func:`resolve_user_agent`).
    """
    builder = _PROVIDER_HEADER_BUILDERS.get(overrides.get("model_provider") or "openai")
    if builder is None:
        return
    # Anthropic stores its endpoint under ``anthropic_api_url``; every other
    # provider uses ``base_url``.
    endpoint = overrides.get("base_url") or overrides.get("anthropic_api_url")
    headers = builder(endpoint, session_id, user_agent)
    if not headers:
        return
    existing = overrides.get("default_headers") or {}
    overrides["default_headers"] = {**headers, **existing}


def _catalog_reasoning_option(caps: Any, option_type: str) -> dict[str, Any] | None:
    """Return the advertised reasoning option of *option_type*, or ``None``.

    Catalogue entries are raw dicts with a ``type`` and, optionally,
    ``values``/``max``; anything that is not a dict is ignored.

    :param caps: A ``ModelCapabilities`` record from the catalogue.
    :param option_type: The option type to look for (``effort``,
        ``toggle``, ``budget_tokens``).
    :returns: The matching option dict, or ``None`` when not advertised.
    """
    for option in caps.reasoning_options or []:
        if isinstance(option, dict) and option.get("type") == option_type:
            return option
    return None


@lru_cache(maxsize=1)
def _model_parameter_rules() -> dict[str, dict[str, dict[str, Any]]]:
    """Load packaged provider/model parameter rules once per process."""
    resource = files("klea_utils").joinpath("model_parameter_rules.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def apply_model_capabilities(overrides: dict[str, Any]) -> None:
    """Gate sampling parameters and inject reasoning settings (in place).

    Called once at the end of :meth:`LLMModel.build_config`, after the
    five-layer merge, so node-level temperatures are filtered too.  Models
    without a known exception and missing from the models.dev catalogue
    (local ollama, an uncatalogued model id, or an offline catalogue) are
    left untouched.

    * ``temperature`` is removed for known model exceptions or when the
      catalogue says the model does not accept it.
    * ``reasoning_effort``, ``thinking_budget_tokens`` and
      ``enable_thinking`` are validated against the model's advertised
      ``reasoning_options`` and translated into the provider's wire
      parameter.  These intermediate keys are always popped, so they never
      reach a provider constructor as unknown kwargs.

    :param overrides: The merged ``config["configurable"]`` dict.
    """
    provider = overrides.get("model_provider") or "openai"
    model = overrides.get("model")
    if not isinstance(model, str) or not model:
        return

    rules = _model_parameter_rules().get(provider, {}).get(model, {})
    if (
        rules.get("temperature") is False
        and overrides.pop("temperature", None) is not None
    ):
        logger.debug("%s/%s: omitting temperature (known limitation)", provider, model)

    caps = get_catalog_model_capabilities(provider, model)
    if caps is None:
        # No catalogue data: retain only the known local exception above.
        return
    logger.debug(f"apply_model_capabilities:\n{caps = }")

    if caps.temperature is False and overrides.pop("temperature", None) is not None:
        logger.debug(
            "apply_model_capabilities: %s/%s rejects temperature; removed it",
            provider,
            model,
        )

    effort = overrides.pop("reasoning_effort", None)
    budget = overrides.pop("thinking_budget_tokens", None)
    enable_thinking = overrides.pop("enable_thinking", None)
    if effort is None and budget is None and enable_thinking is None:
        return

    if caps.reasoning is not True:
        logger.warning(
            "apply_model_capabilities: %s/%s does not advertise reasoning; "
            "dropping reasoning parameters",
            provider,
            model,
        )
        return

    effort_option = _catalog_reasoning_option(caps, "effort")
    budget_option = _catalog_reasoning_option(caps, "budget_tokens")
    toggle_option = _catalog_reasoning_option(caps, "toggle")

    effort_value: str | None = None
    if effort is not None:
        allowed = effort_option.get("values") if effort_option else None
        if isinstance(allowed, list) and effort in allowed:
            effort_value = str(effort)
        else:
            logger.warning(
                "apply_model_capabilities: %s/%s does not support "
                "reasoning_effort=%r; dropping it",
                provider,
                model,
                effort,
            )

    budget_value: int | None = None
    if budget is not None:
        if budget_option is None:
            logger.warning(
                "apply_model_capabilities: %s/%s does not support "
                "thinking_budget_tokens; dropping it",
                provider,
                model,
            )
        elif not isinstance(budget, int) or isinstance(budget, bool):
            logger.warning(
                "apply_model_capabilities: %s/%s got a non-integer "
                "thinking_budget_tokens=%r; dropping it",
                provider,
                model,
                budget,
            )
        else:
            max_budget = budget_option.get("max")
            if isinstance(max_budget, int) and budget > max_budget:
                logger.warning(
                    "apply_model_capabilities: %s/%s thinking_budget_tokens=%r "
                    "exceeds the advertised max %r; dropping it",
                    provider,
                    model,
                    budget,
                    max_budget,
                )
            else:
                budget_value = budget

    if provider == "anthropic":
        # Anthropic Messages API: reasoning is expressed as ``thinking``.
        # ``effort`` is not part of that surface, so it is dropped.
        thinking: dict[str, Any] = {}
        if budget_value is not None:
            thinking = {"type": "enabled", "budget_tokens": budget_value}
        elif toggle_option is not None and enable_thinking is not False:
            thinking = {"type": "enabled"}
        if thinking:
            overrides["thinking"] = thinking
            logger.debug(
                "apply_model_capabilities: %s/%s -> %s",
                provider,
                model,
                thinking,
            )
        return

    # Chat Completions surface: everything goes through ``extra_body`` so a
    # provider class that does not declare the field is not handed an
    # unknown constructor kwarg.  ``budget_tokens`` has no Chat Completions
    # wire parameter and is deferred.
    wire: dict[str, Any] = {}
    if effort_value is not None:
        wire["reasoning_effort"] = effort_value
    elif toggle_option is not None and enable_thinking is not False:
        ladder = effort_option.get("values") if effort_option else None
        if isinstance(ladder, list) and "none" in ladder:
            wire["reasoning_effort"] = "none"
        else:
            logger.debug(
                "apply_model_capabilities: %s/%s toggle reasoning has no "
                "Chat Completions wire parameter; skipping",
                provider,
                model,
            )
    if budget_value is not None:
        logger.debug(
            "apply_model_capabilities: %s/%s budget_tokens has no "
            "Chat Completions wire parameter; skipping",
            provider,
            model,
        )
    if not wire:
        return
    extra_body = overrides.get("extra_body")
    if not isinstance(extra_body, dict):
        extra_body = {}
    extra_body.update(wire)
    overrides["extra_body"] = extra_body
    logger.debug("apply_model_capabilities: %s/%s -> %s", provider, model, wire)


#: Base URL attribute names on the concrete chat model classes returned by
#: ``_ConfigurableModel._model()``.  Each provider exposes its resolved
#: endpoint under a different attribute (e.g. ``ChatOpenAI.openai_api_base``,
#: ``ChatMistralAI.endpoint``, ``ChatAnthropic.anthropic_api_url``), so we
#: cycle through the list and take the first one set rather than keeping a
#: per-provider map.  ``ChatDeepSeek`` redefines the inherited field as
#: ``api_base``, so its ``openai_api_base`` stays ``None`` and the cycle
#: picks up ``api_base``.
_LANGCHAIN_BASE_URL_ATTRS = (
    "openai_api_base",
    "api_base",
    "endpoint",
    "anthropic_api_url",
)


def resolve_langchain_endpoint(instance: Any, config: RunnableConfig) -> str | None:
    """Resolve the base URL/endpoint of a configurable chat model.

    ``create_configurable_model`` returns a generic ``_ConfigurableModel``
    whose concrete provider instance is only built at invoke time (via its
    private ``_model(config)`` method, which is already called on every
    ``ainvoke``).  Native providers (``mistral:``, ``anthropic:``,
    ``deepseek:``, ...) do not carry a ``base_url`` in the configurable
    dict -- the provider resolves its own default endpoint internally --
    so to probe such an endpoint we materialise the concrete instance and
    read its resolved endpoint attribute.

    Cheap by construction: ``_model(config)`` only parses the model string
    and constructs the provider object (module import is cached per
    provider); no network or API calls happen at construction.

    :param instance: The configurable model (``_ConfigurableModel``) whose
        concrete instance to materialise.
    :param config: Per-invoke RunnableConfig carrying the merged
        ``configurable`` dict.
    :returns: The resolved base URL, or ``None`` when the concrete model
        exposes no known endpoint attribute (e.g. plain ``openai:`` models,
        whose default URL lives inside the OpenAI SDK client, not on the
        model object).
    """
    try:
        model = instance._model(config)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"Failed to materialise concrete model for endpoint: {e}")
        return None
    for attr in _LANGCHAIN_BASE_URL_ATTRS:
        value = getattr(model, attr, None)
        if isinstance(value, str) and value:
            logger.debug(f"Resolved endpoint for model via {attr}: {value}")
            return value
    logger.debug("No base URL attribute found on concrete model instance")
    return None


class LLMModel(BaseModel):
    """Container for a single LLM model instance and its runtime configuration.

    ``instance`` holds the model object (typically a ``_ConfigurableModel``
    returned by ``init_chat_model``).  ``role_defaults`` stores role-wide
    default parameters (e.g. ``max_tokens``, ``temperature``) that apply to
    every node sharing this role, unless overridden by node or user config.

    ``build_config()`` performs a five-layer merge:

    **Layer 0**  ---  ``role_defaults``: role-wide parameters (e.g.
    ``{"max_tokens": 4096}``).

    **Layer 1**  ---  ``model_name``: the default model identifier from
    the graph config.

    **Layer 2**  ---  ``context_overrides``: per-request fields from the API
    (``model``, ``api_key``, etc.).  Only applied when ``modifiable=True``,
    and skipping any keys frozen by node defaults.

    **Layer 3**  ---  ``node_defaults``: frozen per-node defaults (always win).

    **Layer 4**  ---  ``provider_defaults``: per-provider defaults from the
    graph config (e.g. HuggingFace role budgets), applied *after* the model
    string is parsed so the resolved provider is known.  Applied with
    ``setdefault`` so explicit role/context/node values always win.

    ``modifiable`` controls whether the model can be changed at runtime
    (both the API and web UI reject modifications to locked roles).
    Set to ``False`` to lock a role (e.g. guard) against user overrides
    in managed deployments.

    ``required`` marks roles that need a default model for the app to
    function (e.g. ``chat``).  At startup, required roles with an empty
    model trigger a warning (not a failure) listing the environment
    variables to set.  Optional roles (e.g. ``guard``) are skipped when
    their model is empty.
    """

    model_name: str = ""
    #: Inference kind the role's model must provide.  ``text_generation``
    #: covers chat LLMs (chat/plan/tool_picker/guard), resolved through
    #: ``create_configurable_model``; ``embedding`` covers vector embedders,
    #: resolved through :func:`setup_embedding`.  Reserved future values:
    #: ``decision`` (System One / Jev-style typed-decisions), ``reranking``
    #: and ``classification``.
    model_type: Literal["text_generation", "embedding"] = "text_generation"
    instance: Any
    role_defaults: dict[str, Any] = {}
    provider_defaults: dict[str, dict[str, Any]] = {}
    modifiable: bool = True
    required: bool = True
    #: Klea User-Agent sent to OpenAI-compatible endpoints (``klea-agent/<v>``).
    user_agent: str = ""

    def build_config(
        self,
        context_overrides: dict[str, Any] | None = None,
        node_defaults: dict[str, Any] | None = None,
        session_id: str | None = None,
    ) -> RunnableConfig:
        """Merge up to five layers of model configuration into a ``RunnableConfig``.

        Layer order (lowest -> highest priority):

        0. ``self.role_defaults``   ---   role-wide parameters
        1. ``self.model_name``      ---   role model from graph config
        2. ``context_overrides``    ---   per-request user overrides
        3. ``node_defaults``        ---   frozen per-node defaults
        4. ``self.provider_defaults`` ---  per-provider defaults (``setdefault``)

        :param context_overrides: Per-request fields from the API
            (e.g. ``model``, ``api_key``).  Only applied when
            ``self.modifiable is True``, and skipping any keys
            present in ``node_defaults``.
        :param node_defaults: Frozen per-node defaults (e.g.
            ``{"temperature": 0.3}``).  Always win.
        :param session_id: Per-conversation session id (LangGraph ``thread_id``)
            used for the opencode ``x-opencode-session`` header.
        :returns: A ``RunnableConfig`` with the ``configurable`` key
            populated.
        """
        logger.debug(
            f"{self.modifiable = }\n"
            f"{self.role_defaults = }\n"
            f"{self.model_name = }\n"
            f"{mask_sensitive(context_overrides or {}) = }\n"
            f"{node_defaults = }"
        )

        # Layer 0: role-wide defaults from graph config
        overrides: dict[str, Any] = dict(self.role_defaults)
        logger.debug(f"Layer 0 (role defaults):\n{mask_sensitive(overrides) = }")

        # Layer 1: role model identifier
        overrides["model"] = self.model_name
        logger.debug(f"Layer 1 (model):\n{mask_sensitive(overrides) = }")

        # Layer 2: context overrides (only if modifiable).
        # Skip any keys the node has frozen in model_defaults.
        if self.modifiable and context_overrides:
            for k, v in context_overrides.items():
                if node_defaults and k in node_defaults:
                    logger.debug(
                        f"Skipping context override '{k}' (frozen by node defaults)"
                    )
                    continue
                overrides[k] = v
            logger.debug(f"Layer 2 (context):\n{mask_sensitive(overrides) = }")

        # Layer 3: node defaults  ---  always win
        if node_defaults:
            overrides.update(node_defaults)
            logger.debug(f"Layer 3 (node defaults):\n{mask_sensitive(overrides) = }")

        # Parse the final model string into LangChain-compatible components.
        # Klea stores full provider-prefixed model strings internally (e.g.
        # "custom:gpt-4o:https://endpoint/v1"), but the _ConfigurableModel
        # expects the bare model name plus separate model_provider and base_url.
        # parse_model_name is defined in this module  ---  no lazy import needed.
        parsed = parse_model_name(overrides["model"])
        overrides["model"] = parsed.model_name
        if parsed.provider and parsed.provider == "custom":
            # The suffix may be a bare base URL (default: OpenAI Chat
            # Completions) or a full endpoint URL whose surface we detect
            # (chat completions / responses / messages).  See
            # resolve_custom_endpoint.
            if parsed.suffix:
                custom_endpoint: CustomEndpoint = resolve_custom_endpoint(parsed.suffix)
                overrides["model_provider"] = custom_endpoint.model_provider
                if custom_endpoint.model_provider == "anthropic":
                    # Anthropic's LangChain field is anthropic_api_url, and its
                    # SDK re-appends /v1/messages to the stripped base URL.
                    overrides["anthropic_api_url"] = custom_endpoint.base_url
                else:
                    overrides["base_url"] = custom_endpoint.base_url
                if custom_endpoint.use_responses_api is not None:
                    overrides["use_responses_api"] = custom_endpoint.use_responses_api
            else:
                overrides["model_provider"] = "openai"
        # for certain providers, we do not want to use the models dev
        # catalogue, since langchain handles them natively
        elif parsed.provider:
            overrides["model_provider"] = parsed.provider
            # explicit end point url
            if parsed.suffix:
                overrides["base_url"] = parsed.suffix
            else:
                if parsed.provider not in MODELS_DEV_PROVIDERS_IGNORED:
                    # No explicit endpoint (``provider:model``): resolve it from
                    # the models.dev catalog when the provider is an OpenAI- or
                    # Anthropic-compatible endpoint, so users need not write a
                    # ``custom:`` URL.  Native SDK providers (no catalog ``api``)
                    # are left to LangChain, which knows their default endpoint.
                    endpoint = resolve_catalog_provider_endpoint(
                        parsed.provider, parsed.model_name
                    )
                    if endpoint is not None:
                        overrides["model_provider"] = endpoint.model_provider
                        if endpoint.model_provider == "anthropic":
                            overrides["anthropic_api_url"] = endpoint.base_url
                        else:
                            overrides["base_url"] = endpoint.base_url
                        if endpoint.use_responses_api is not None:
                            overrides["use_responses_api"] = endpoint.use_responses_api
        logger.debug(f"After model string parse:\n{mask_sensitive(overrides) = }")

        # A custom or catalog-resolved Anthropic endpoint still authenticates
        # with the generic key users set as OPENAI_API_KEY (ChatAnthropic
        # itself reads ANTHROPIC_API_KEY).  Copy it across so one key works
        # for every non-native custom surface; an explicit api_key override
        # wins.  The native ``anthropic:`` provider keeps ANTHROPIC_API_KEY.
        if (
            parsed.provider != "anthropic"
            and overrides.get("model_provider") == "anthropic"
        ):
            require_extra("langchain_anthropic", "anthropic")
            custom_key = overrides.get("api_key") or os.environ.get("OPENAI_API_KEY")
            if custom_key:
                overrides.setdefault("anthropic_api_key", custom_key)
            logger.debug(
                f"After anthropic key mapping:\n{mask_sensitive(overrides) = }"
            )

        # Inject HuggingFace from_model_id kwargs derived from the model
        # string suffix.  These are not fields on ChatHuggingFace itself
        # (they flow through to HuggingFaceEndpoint) so they'd be filtered
        # out later  ---  we set them here so they survive provider filtering.
        # A bare ``huggingface:<model>`` defaults to the hosted Inference
        # Providers API (``auto``); ``:local`` opts into the local pipeline.
        if overrides.get("model_provider") == "huggingface":
            hf_backend = resolve_huggingface_backend(parsed.model_name, parsed.suffix)
            overrides["model"] = hf_backend.model_id
            for key, value in hf_backend.kwargs.items():
                overrides.setdefault(key, value)
            logger.debug(
                f"HuggingFace backend resolved:\n{mask_sensitive(overrides) = }"
            )

        # Layer 4: per-provider defaults from graph config.  Only fills in
        # keys not already set by role/context/node layers (setdefault), so
        # explicit values always win.  The provider is resolved by now.
        provider = overrides.get("model_provider") or "openai"
        provider_defaults = self.provider_defaults.get(provider)
        if provider_defaults:
            for k, v in provider_defaults.items():
                overrides.setdefault(k, v)
            logger.debug(
                f"Layer 4 (provider defaults):\n{mask_sensitive(overrides) = }"
            )

        # Map generic "api_key" to provider-specific token field names so a
        # single user-facing field works across all providers.
        if "api_key" in overrides:
            overrides.setdefault("huggingfacehub_api_token", overrides["api_key"])
            logger.debug(f"After api_key mapping:\n{mask_sensitive(overrides) = }")

        # Provider-specific request headers (Klea User-Agent; opencode session
        # header on opencode-hosted endpoints).
        apply_provider_overrides(
            overrides, session_id=session_id, user_agent=self.user_agent
        )

        # Per-model parameter gating from the models.dev catalogue: drop
        # ``temperature`` where the model rejects it and translate any
        # requested reasoning settings into the provider's wire parameter.
        # Runs on the fully merged dict, so node-level temperatures are
        # covered too.  Uncatalogued models are left untouched.
        apply_model_capabilities(overrides)

        # Disable model streaming.  ``astream_events`` (the graph runner)
        # forces chat models to stream, and LangChain's streamed
        # ``usage_metadata`` merge then sums input/total tokens across chunks
        # for providers that report usage per chunk (VLLM, HuggingFace
        # Inference Providers, ...), inflating them massively
        # (https://github.com/langchain-ai/langchain/issues/30429).  This must
        # be an *instance field*, not a per-call ``stream=False`` kwarg:
        # ``with_structured_output`` wraps the model in a ``RunnableMap`` that
        # does not forward call kwargs, so a call-level flag is dropped on the
        # structured-output path every planning/evaluation node uses.  The
        # gate is ``BaseChatModel._streaming_disabled``, which reads the fields.
        #
        # ``disable_streaming`` is a ``BaseChatModel`` field and works for
        # every provider except HuggingFace: its ``from_model_id`` reroutes
        # unknown constructor kwargs into ``model_kwargs`` (sent as inference
        # params), so passing ``disable_streaming`` reaches
        # ``chat_completion`` and breaks the call.  HuggingFace instead uses its
        # ``streaming`` field (also honoured by ``_streaming_disabled`` and not
        # leaked); it must be set explicitly, since the default ``False`` is not
        # recorded in ``model_fields_set``.
        if overrides.get("model_provider") == "huggingface":
            overrides["streaming"] = False
        else:
            overrides["disable_streaming"] = True

        # Wrap in the "configurable" key expected by _ConfigurableModel.
        return cast(RunnableConfig, {"configurable": overrides})


def _role_is_missing(cfg: Any) -> bool:
    """Return whether a single role's model config has no usable model.

    Accepts either the resolved API config dict (``{"model": ...,
    "required": ...}``) or an :class:`LLMModel` (``model_name`` /
    ``required`` attributes), so the same predicate serves the graph's
    startup check and the frontends.
    """
    if isinstance(cfg, Mapping):
        required = cfg.get("required", True)
        model = cfg.get("model")
    else:
        required = getattr(cfg, "required", True)
        model = getattr(cfg, "model_name", None)
    return bool(required) and not model


def missing_required_roles(models: Mapping[str, Any]) -> list[str]:
    """Return the roles that are required but have no model configured.

    Single source of truth for the "is a required model missing?"
    predicate, shared by the graph's startup warning
    (``BaseLangGraph._check_required_models``) and the frontends (which
    need it to decide whether a query may be sent and to point the user
    at the model selector).

    Values may be either the resolved API config dict returned by the
    model endpoints (e.g. ``GET /chat/{user_id}/models/active``, with
    ``model`` / ``required`` keys) or :class:`LLMModel` instances (with
    ``model_name`` / ``required``).  A role is missing when ``required``
    is true (the default) and its model is empty.  Roles are returned in
    the input's iteration order.

    :param models: Mapping of role name to its config dict or object.
    :returns: Required role names with no model set.
    """
    return [role for role, cfg in models.items() if _role_is_missing(cfg)]


def get_last_n_conversations(
    all_messages, start: int = 0, stop: int | None = None
) -> tuple[str, list[BaseMessage]]:
    """Get recent conversations between start and stop indices.

    Returns the conversation as a single text block (used as prompt/summary
    input) along with the ordered ``BaseMessage`` objects, preserving the
    interleaved user/assistant order of the original history.

    :param all_messages: all the messages
    :param start: start index
    :param stop: stop index
    :returns: (conversation, ordered list of human/ai messages)

    """
    logger.debug(f"{start = }; {stop = }")
    conv_messages: list[BaseMessage] = [
        msg
        for msg in all_messages[start:stop]
        if isinstance(msg, (HumanMessage, AIMessage))
    ]
    conversation = ""
    for msg in conv_messages:
        if isinstance(msg, HumanMessage):
            conversation += f"{msg.pretty_repr()}"
        else:
            conversation += f": {msg.pretty_repr()}"

    logger.debug(f"{conversation = }")

    return (conversation.replace("{", "{{").replace("}", "}}"), conv_messages)


def get_recent_messages(
    messages, max_chars: int, keep_at_least: int = 1
) -> list[BaseMessage]:
    """Return the most recent human/ai messages bounded by *max_chars*.

    Walks backwards through *messages* (in their original interleaved order)
    accumulating ``pretty_repr()`` length until *max_chars* would be
    exceeded.  The first *keep_at_least* messages are always included, so
    the latest exchange is never dropped even when it alone exceeds the
    budget.

    :param messages: All conversation messages.
    :param max_chars: Maximum total characters of the returned window.
    :param keep_at_least: Minimum number of messages to always include.
    :returns: Ordered list of recent human/ai messages.
    """
    recent: list[BaseMessage] = []
    total = 0
    for msg in reversed(messages):
        if not isinstance(msg, (HumanMessage, AIMessage)):
            continue
        length = len(msg.pretty_repr())
        if len(recent) >= keep_at_least and total + length > max_chars:
            break
        recent.append(msg)
        total += length
    recent.reverse()
    logger.debug(f"{len(recent) = } recent messages, {total} chars")
    return recent


def escape_prompt_braces(text: str) -> str:
    """Escape ``{`` and ``}`` for safe embedding in a prompt template.

    ``ChatPromptTemplate`` parses ``{...}`` in its *template* strings as input
    variables, so dynamic text concatenated into a template (a context
    summary, a generated JSON schema, configured domain text) must be escaped
    or a brace in it raises ``INVALID_PROMPT_INPUT``.  Text passed as a
    template *variable value*, and message objects placed in the prompt, are
    not templated and need no escaping.

    :param text: Dynamic text to embed in a prompt template.
    :returns: The text with braces doubled (``{`` -> ``{{``, ``}`` -> ``}}``).
    """
    return text.replace("{", "{{").replace("}", "}}")


def add_memory_to_prompt(context_summary: str) -> str:
    """Add the context summary to the system prompt.

    Returns a text block framing the previous-context summary.  Recent
    conversation messages are no longer flattened into this block: they are
    injected as real message objects by the node's prompt assembly (see
    ``klea_utils.nodes.base``).

    The summary is dynamic text concatenated into the system prompt *template*,
    so its braces are escaped (:func:`escape_prompt_braces`); a summary that
    echoes a JSON/code fragment from the conversation would otherwise be parsed
    as a template variable.

    :param context_summary: Summary of the past conversation.
    :returns: Prompt text block, or ``""`` when there is no summary.
    """
    ret_string = ""

    directive = dedent("""

        ## Previous context

        IMPORTANT:

        - Consider both the latest user message AND the conversation history.

    """)

    if len(context_summary):
        ret_string += dedent(f"""

        ### Context summary

        Here is a concise summary of the past conversation to maintain continuity:

        {escape_prompt_braces(context_summary)}

        """)

    if len(ret_string):
        ret_string += directive

    return ret_string


@lru_cache(maxsize=10000)
def load_prompt(prompt_name: str, prompt_registry_location: str):
    """Load a prompt from file called prompt_name.md

    :param str: prompt file name
    :param prompt_registry_location: location of prompts folder/registry
    :returns: loaded prompt text

    """
    base = Path(prompt_registry_location).resolve()
    prompt_path = (base / f"{prompt_name}.md").resolve()
    # Prevent path traversal (e.g. prompt_name="../../etc/passwd")
    try:
        prompt_path.relative_to(base)
    except ValueError:
        raise FileNotFoundError(
            f"Invalid prompt name {prompt_name!r}: outside registry"
        ) from None
    if not prompt_path.is_file():
        raise FileNotFoundError(f"{prompt_path} was not found")

    with open(prompt_path, "r", encoding="utf-8") as f:
        return f.read()
