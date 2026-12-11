"""Tests for LLMModel.build_config() — the four-layer config merge.

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
from typing import Any, cast
from unittest import mock

import pytest
from klea_utils.llm import LLMModel, apply_model_capabilities
from klea_utils.models_catalog import ModelCapabilities

logging.basicConfig(level=logging.DEBUG)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def build(
    role_defaults=None,
    model_name="ollama:qwen3:0.6b",
    modifiable=True,
    context_overrides=None,
    node_defaults=None,
    provider_defaults=None,
):
    """Convenience wrapper: create an LLMModel and call build_config()."""
    model = LLMModel(
        model_name=model_name,
        instance=None,
        role_defaults=role_defaults or {},
        modifiable=modifiable,
        provider_defaults=provider_defaults or {},
    )
    return model.build_config(
        context_overrides=context_overrides,
        node_defaults=node_defaults,
    )


def configurable(config):
    """Extract the ``configurable`` dict from the returned RunnableConfig."""
    return config["configurable"]


def caps(temperature=None, reasoning=False, reasoning_options=None):
    """Build a stand-in ``ModelCapabilities`` record for the accessor."""
    return ModelCapabilities(
        temperature=temperature,
        reasoning=reasoning,
        reasoning_options=reasoning_options,
    )


def patch_capabilities(value):
    """Patch the capability accessor where ``klea_utils.llm`` imported it."""
    return mock.patch(
        "klea_utils.llm.get_catalog_model_capabilities", return_value=value
    )


# ---------------------------------------------------------------------------
# Per-model parameter gating from the models.dev catalogue
# ---------------------------------------------------------------------------


class TestModelCapabilityGating:
    """``apply_model_capabilities`` runs at the end of ``build_config()``."""

    @pytest.mark.parametrize("capabilities", [None, caps(temperature=True)])
    def test_luna_omits_temperature_even_with_missing_or_permissive_catalogue(
        self, capabilities
    ):
        with patch_capabilities(capabilities):
            c = configurable(
                build(
                    model_name="openai:gpt-6-luna", node_defaults={"temperature": 0.3}
                )
            )
        assert "temperature" not in c
        assert c["model"] == "gpt-6-luna"

    def test_luna_preserves_reasoning_effort(self):
        record = caps(
            temperature=True,
            reasoning=True,
            reasoning_options=[{"type": "effort", "values": ["none", "high"]}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="openai:gpt-6-luna",
                    node_defaults={"temperature": 0.3},
                    context_overrides={"reasoning_effort": "high"},
                )
            )
        assert "temperature" not in c
        assert c["extra_body"]["reasoning_effort"] == "high"

    def test_custom_endpoint_does_not_inherit_openai_rule(self):
        with patch_capabilities(caps(temperature=True)):
            c = configurable(
                build(
                    model_name="custom:gpt-6-luna", node_defaults={"temperature": 0.3}
                )
            )
        assert c["temperature"] == 0.3

    def test_missing_catalogue_preserves_reasoning_inputs(self):
        overrides = {
            "model_provider": "openai",
            "model": "gpt-6-luna",
            "temperature": 0.3,
            "reasoning_effort": "high",
        }
        with patch_capabilities(None):
            apply_model_capabilities(overrides)
        assert "temperature" not in overrides
        assert overrides["reasoning_effort"] == "high"

    def test_model_api_reports_resolved_luna_capabilities(self):
        from klea_utils.api.models import _model_capabilities

        with mock.patch(
            "klea_utils.api.models.get_catalog_model_capabilities",
            return_value=caps(temperature=True, reasoning=True),
        ):
            result = _model_capabilities("openai", ["gpt-6-luna"])
        assert result["gpt-6-luna"]["temperature"] is False
        assert result["gpt-6-luna"]["reasoning"] is True

    def test_luna_override_does_not_apply_to_other_providers(self):
        with patch_capabilities(caps(temperature=True)):
            c = configurable(
                build(
                    model_name="anthropic:gpt-6-luna",
                    node_defaults={"temperature": 0.3},
                )
            )
        assert c["temperature"] == 0.3

    def test_temperature_removed_when_model_rejects_it(self):
        with patch_capabilities(caps(temperature=False)):
            c = configurable(
                build(
                    model_name="openai:gpt-6-sol",
                    node_defaults={"temperature": 0.5},
                )
            )
        assert "temperature" not in c

    def test_temperature_kept_when_model_accepts_it(self):
        with patch_capabilities(caps(temperature=True)):
            c = configurable(
                build(
                    model_name="openai:gpt-4o",
                    node_defaults={"temperature": 0.5},
                )
            )
        assert c["temperature"] == 0.5

    def test_temperature_kept_for_uncatalogued_model(self):
        with patch_capabilities(None):
            c = configurable(
                build(
                    model_name="ollama:qwen3:0.6b",
                    node_defaults={"temperature": 0.5},
                )
            )
        assert c["temperature"] == 0.5

    def test_no_capabilities_leaves_config_untouched(self):
        baseline = configurable(
            build(
                model_name="ollama:qwen3:0.6b",
                node_defaults={"temperature": 0.4},
            )
        )
        with patch_capabilities(None):
            c = configurable(
                build(
                    model_name="ollama:qwen3:0.6b",
                    node_defaults={"temperature": 0.4},
                )
            )
        assert c == baseline

    def test_effort_maps_to_reasoning_effort(self):
        record = caps(
            temperature=False,
            reasoning=True,
            reasoning_options=[{"type": "effort", "values": ["low", "medium", "high"]}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="openai:gpt-5.6-sol",
                    context_overrides={"reasoning_effort": "high"},
                )
            )
        # The intermediate key is consumed and never reaches the provider.
        assert "reasoning_effort" not in c
        assert c["extra_body"]["reasoning_effort"] == "high"

    def test_effort_outside_advertised_values_is_dropped(self):
        record = caps(
            reasoning=True,
            reasoning_options=[{"type": "effort", "values": ["low", "medium", "high"]}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="openai:gpt-5.6-sol",
                    context_overrides={"reasoning_effort": "max"},
                )
            )
        assert "reasoning_effort" not in c
        assert "extra_body" not in c

    def test_toggle_maps_to_reasoning_effort_none(self):
        record = caps(
            reasoning=True,
            reasoning_options=[
                {"type": "effort", "values": ["none", "low"]},
                {"type": "toggle"},
            ],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="openai:gpt-5.6-sol",
                    context_overrides={"enable_thinking": True},
                )
            )
        assert "enable_thinking" not in c
        assert c["extra_body"]["reasoning_effort"] == "none"

    def test_budget_tokens_maps_to_thinking_on_anthropic(self):
        record = caps(
            reasoning=True,
            reasoning_options=[{"type": "budget_tokens", "max": 8192}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="anthropic:claude-opus-5",
                    context_overrides={"thinking_budget_tokens": 4096},
                )
            )
        assert "thinking_budget_tokens" not in c
        assert c["thinking"] == {"type": "enabled", "budget_tokens": 4096}

    def test_budget_tokens_above_advertised_max_is_dropped(self):
        record = caps(
            reasoning=True,
            reasoning_options=[{"type": "budget_tokens", "max": 8192}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="anthropic:claude-opus-5",
                    context_overrides={"thinking_budget_tokens": 16384},
                )
            )
        assert "thinking_budget_tokens" not in c
        assert "thinking" not in c

    def test_budget_tokens_has_no_chat_completions_wire_field(self):
        record = caps(
            reasoning=True,
            reasoning_options=[{"type": "budget_tokens", "max": 8192}],
        )
        with patch_capabilities(record):
            c = configurable(
                build(
                    model_name="openai:gpt-5.6-sol",
                    context_overrides={"thinking_budget_tokens": 4096},
                )
            )
        assert "thinking_budget_tokens" not in c
        assert "extra_body" not in c
        assert "thinking" not in c

    def test_reasoning_parameters_dropped_for_non_reasoning_model(self):
        with patch_capabilities(caps(temperature=True, reasoning=False)):
            c = configurable(
                build(
                    model_name="openai:gpt-4o",
                    context_overrides={"reasoning_effort": "high"},
                )
            )
        assert "reasoning_effort" not in c
        assert "extra_body" not in c


# ---------------------------------------------------------------------------
# Layer 0: role_defaults
# ---------------------------------------------------------------------------


class TestRoleDefaults:
    """Layer 0 — role-wide defaults from graph config."""

    def test_empty(self):
        c = configurable(build())
        assert c["model"] == "qwen3:0.6b"
        assert c["model_provider"] == "ollama"

    def test_with_role_defaults(self):
        c = configurable(build(role_defaults={"max_tokens": 4096}))
        assert c["max_tokens"] == 4096
        assert c["model"] == "qwen3:0.6b"

    def test_role_defaults_do_not_override_model(self):
        c = configurable(build(role_defaults={"model": "should-be-ignored"}))
        # model comes from Layer 1 (model_name), not Layer 0
        assert c["model"] == "qwen3:0.6b"


# ---------------------------------------------------------------------------
# Layer 2: context_overrides + modifiable
# ---------------------------------------------------------------------------


class TestContextOverrides:
    """Layer 2 — per-request user overrides."""

    def test_overrides_role_defaults_when_modifiable(self):
        c = configurable(
            build(
                role_defaults={"temperature": 0.3},
                context_overrides={"temperature": 0.7},
            )
        )
        assert c["temperature"] == 0.7

    def test_ignored_when_not_modifiable(self):
        c = configurable(
            build(
                role_defaults={"temperature": 0.3},
                modifiable=False,
                context_overrides={"temperature": 0.7},
            )
        )
        # temperature stays with role_defaults because modifiable is False
        assert c["temperature"] == 0.3

    def test_model_provider_from_override(self):
        c = configurable(
            build(
                model_name="ollama:qwen3:0.6b",
                context_overrides={"model": "openai:gpt-4o"},
            )
        )
        assert c["model"] == "gpt-4o"
        assert c["model_provider"] == "openai"

    def test_api_key_from_override(self):
        c = configurable(
            build(
                context_overrides={"api_key": "sk-test"},
            )
        )
        assert c["api_key"] == "sk-test"
        # Should also map to huggingfacehub_api_token
        assert c.get("huggingfacehub_api_token") == "sk-test"


# ---------------------------------------------------------------------------
# Layer 3: node_defaults (frozen)
# ---------------------------------------------------------------------------


class TestNodeDefaults:
    """Layer 3 — frozen per-node defaults (always win)."""

    def test_node_defaults_applied(self):
        c = configurable(build(node_defaults={"temperature": 0.0}))
        assert c["temperature"] == 0.0

    def test_node_defaults_beat_role_defaults(self):
        c = configurable(
            build(
                role_defaults={"temperature": 0.3},
                node_defaults={"temperature": 0.0},
            )
        )
        assert c["temperature"] == 0.0

    def test_node_defaults_freeze_against_context(self):
        """Context override for a field in node_defaults must be skipped."""
        c = configurable(
            build(
                modifiable=True,
                context_overrides={
                    "temperature": 0.9,
                    "model": "openai:gpt-4o",
                },
                node_defaults={"temperature": 0.0},
            )
        )
        # temperature is frozen by node_defaults
        assert c["temperature"] == 0.0
        # model is not in node_defaults, so context wins
        assert c["model"] == "gpt-4o"

    def test_node_defaults_freeze_model(self):
        """Node pins a specific model; context override should be skipped."""
        c = configurable(
            build(
                model_name="ollama:qwen3:0.6b",
                context_overrides={"model": "openai:gpt-4o"},
                node_defaults={"model": "ollama:qwen3:0.6b"},
            )
        )
        assert c["model"] == "qwen3:0.6b"
        assert c["model_provider"] == "ollama"


# ---------------------------------------------------------------------------
# Model string parsing
# ---------------------------------------------------------------------------


class TestModelParsing:
    """Final model string is parsed into LangChain-compatible components."""

    def test_ollama_model_string(self):
        c = configurable(build(model_name="ollama:qwen3:0.6b"))
        assert c["model"] == "qwen3:0.6b"
        assert c["model_provider"] == "ollama"

    def test_custom_model_string(self):
        """custom: prefix should map to model_provider=openai + base_url."""
        c = configurable(build(model_name="custom:gpt-4o:https://my-endpoint/v1"))
        assert c["model"] == "gpt-4o"
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://my-endpoint/v1"

    def test_openai_model_string(self):
        c = configurable(build(model_name="openai:gpt-4o"))
        assert c["model"] == "gpt-4o"
        assert c["model_provider"] == "openai"

    def test_no_provider_model_string(self):
        """Bare model name with no prefix — provider is None, left unset."""
        c = configurable(build(model_name="gpt-4o"))
        assert c["model"] == "gpt-4o"
        assert c.get("model_provider") is None or c["model_provider"] == ""


class TestHuggingFaceBackend:
    """The HF backend is selected by the third model-string segment.

    A bare ``huggingface:<model>`` must default to the hosted Inference
    Providers API (never a silent local download); ``:local`` opts in.
    """

    def test_no_suffix_is_hosted_auto(self):
        c = configurable(build(model_name="huggingface:org/model"))
        assert c["model_provider"] == "huggingface"
        assert c["model"] == "org/model"
        assert c["backend"] == "endpoint"
        assert c["provider"] == "auto"

    def test_local_suffix_uses_pipeline(self):
        c = configurable(build(model_name="huggingface:org/model:local"))
        assert c["model_provider"] == "huggingface"
        assert c["model"] == "org/model"
        assert c["backend"] == "pipeline"
        assert "provider" not in c

    def test_inference_provider_suffix(self):
        c = configurable(build(model_name="huggingface:org/model:deepinfra"))
        assert c["backend"] == "endpoint"
        assert c["provider"] == "deepinfra"
        assert c["model"] == "org/model"

    def test_routing_policy_appended_to_model_id(self):
        """Policies are appended to the model id, provider stays auto."""
        c = configurable(build(model_name="huggingface:org/model:cheapest"))
        assert c["backend"] == "endpoint"
        assert c["provider"] == "auto"
        assert c["model"] == "org/model:cheapest"

    def test_explicit_backend_is_not_overwritten(self):
        """A backend set by an earlier layer (context) wins (setdefault)."""
        c = configurable(
            build(
                model_name="huggingface:org/model",
                context_overrides={"backend": "pipeline"},
            )
        )
        assert c["backend"] == "pipeline"


# ---------------------------------------------------------------------------
# api_key -> huggingfacehub_api_token mapping
# ---------------------------------------------------------------------------


class TestApiKeyMapping:
    """api_key should be mirrored to huggingfacehub_api_token."""

    def test_api_key_mapped_when_set(self):
        c = configurable(build(context_overrides={"api_key": "sk-abc123"}))
        assert c["api_key"] == "sk-abc123"
        assert c.get("huggingfacehub_api_token") == "sk-abc123"

    def test_huggingfacehub_api_token_not_set_without_api_key(self):
        c = configurable(build())
        assert "huggingfacehub_api_token" not in c

    def test_huggingfacehub_api_token_not_overwritten(self):
        """If both api_key and huggingfacehub_api_token are provided,
        setdefault should not overwrite the existing token."""
        c = configurable(
            build(
                context_overrides={
                    "api_key": "sk-abc",
                    "huggingfacehub_api_token": "hf-xyz",
                }
            )
        )
        assert c["huggingfacehub_api_token"] == "hf-xyz"


# ---------------------------------------------------------------------------
# Layer 4: provider_defaults (post-parse, setdefault)
# ---------------------------------------------------------------------------


class TestProviderDefaults:
    """Layer 4 - per-provider defaults from graph config."""

    def test_applied_for_matching_provider(self):
        c = configurable(
            build(
                model_name="huggingface:org/model:auto",
                provider_defaults={
                    "huggingface": {"max_output_tokens": 2048, "temperature": 0.1}
                },
            )
        )
        assert c["max_output_tokens"] == 2048
        assert c["temperature"] == 0.1

    def test_ignored_for_other_provider(self):
        c = configurable(
            build(
                model_name="openai:gpt-4o",
                provider_defaults={"huggingface": {"max_output_tokens": 2048}},
            )
        )
        assert "max_output_tokens" not in c

    def test_role_defaults_win_over_provider_defaults(self):
        c = configurable(
            build(
                model_name="huggingface:org/model:auto",
                role_defaults={"max_output_tokens": 4096, "temperature": 0.5},
                provider_defaults={
                    "huggingface": {"max_output_tokens": 2048, "temperature": 0.1}
                },
            )
        )
        assert c["max_output_tokens"] == 4096
        assert c["temperature"] == 0.5


# ---------------------------------------------------------------------------
# Integration: all layers together
# ---------------------------------------------------------------------------


class TestModelType:
    """``LLMModel.model_type`` is the model inference-kind axis."""

    def test_defaults_to_text_generation(self):
        assert LLMModel(instance=None).model_type == "text_generation"

    def test_embedding_kind_is_explicit(self):
        assert LLMModel(instance=None, model_type="embedding").model_type == "embedding"

    def test_rejects_unknown_kind(self):
        with pytest.raises(ValueError):
            LLMModel(instance=None, model_type=cast(Any, "nonsense"))


class TestFullMerge:
    """All four layers combined — verify precedence."""

    def test_full_precedence(self):
        c = configurable(
            build(
                role_defaults={"max_tokens": 2048, "temperature": 0.3},
                model_name="custom:my-model:https://example.com/v1",
                modifiable=True,
                context_overrides={
                    "model": "ollama:llama3:latest",
                    "temperature": 0.7,
                },
                node_defaults={"temperature": 0.0},
            )
        )
        # Layer 3 wins for temperature
        assert c["temperature"] == 0.0
        # Layer 2 wins for model (not frozen)
        assert c["model"] == "llama3:latest"
        assert c["model_provider"] == "ollama"
        # Layer 0 still present (not overridden by anything)
        assert c["max_tokens"] == 2048


# ---------------------------------------------------------------------------
# custom: endpoint surface detection
# ---------------------------------------------------------------------------


class TestModelVariant:
    """A trailing ``#variant`` is split off the model id and restored on join."""

    def test_variant_round_trip(self):
        from klea_utils.llm import join_model_string, parse_model_name

        parsed = parse_model_name("openai:gpt-4o#thinking")
        assert parsed.provider == "openai"
        assert parsed.model_name == "gpt-4o"
        assert parsed.variant == "thinking"
        assert (
            join_model_string(
                parsed.provider, parsed.model_name, parsed.suffix, parsed.variant
            )
            == "openai:gpt-4o#thinking"
        )

    def test_no_variant_string_unchanged(self):
        from klea_utils.llm import join_model_string, parse_model_name

        parsed = parse_model_name("openai:gpt-4o")
        assert parsed.variant is None
        assert (
            join_model_string(
                parsed.provider, parsed.model_name, parsed.suffix, parsed.variant
            )
            == "openai:gpt-4o"
        )

    def test_hash_inside_model_id_splits_on_last_hash(self):
        from klea_utils.llm import parse_model_name

        parsed = parse_model_name("openai:org/model#a#thinking")
        assert parsed.model_name == "org/model#a"
        assert parsed.variant == "thinking"


class TestCustomEndpointSurface:
    """``custom:`` model strings map their endpoint suffix to a surface."""

    def _config(self, model_name, **kwargs):
        model = LLMModel(
            model_name=model_name,
            instance=None,
            user_agent="klea-agent/0.0.1",
        )
        return configurable(model.build_config(**kwargs))

    def test_base_url_defaults_to_openai(self):
        c = self._config("custom:some-model:https://opencode.ai/zen/go/v1/")
        assert c["model_provider"] == "openai"
        # Bare base URL is preserved verbatim for backward compatibility.
        assert c["base_url"] == "https://opencode.ai/zen/go/v1/"
        assert "use_responses_api" not in c

    def test_chat_completions_endpoint(self):
        c = self._config(
            "custom:deepseek-v4.1-flash:https://opencode.ai/zen/go/v1/chat/completions"
        )
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://opencode.ai/zen/go/v1"
        assert c["use_responses_api"] is False

    def test_responses_endpoint(self):
        c = self._config(
            "custom:muse-spark-1.3-contributor:https://opencode.ai/zen/go/v1/responses"
        )
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://opencode.ai/zen/go/v1"
        assert c["use_responses_api"] is True

    def test_messages_endpoint(self):
        pytest.importorskip("langchain_anthropic")
        c = self._config("custom:minimax-m3:https://opencode.ai/zen/go/v1/messages")
        assert c["model_provider"] == "anthropic"
        # The Anthropic SDK re-appends /v1/messages, so /v1 is stripped too.
        assert c["anthropic_api_url"] == "https://opencode.ai/zen/go"
        assert "base_url" not in c

    def test_messages_copies_openai_api_key_from_env(self, monkeypatch):
        pytest.importorskip("langchain_anthropic")
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        c = self._config("custom:minimax-m3:https://opencode.ai/zen/go/v1/messages")
        assert c["anthropic_api_key"] == "env-key"

    def test_messages_prefers_explicit_api_key(self, monkeypatch):
        pytest.importorskip("langchain_anthropic")
        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        c = self._config(
            "custom:minimax-m3:https://opencode.ai/zen/go/v1/messages",
            context_overrides={"api_key": "override-key"},
        )
        assert c["anthropic_api_key"] == "override-key"

    def test_messages_without_any_key(self, monkeypatch):
        pytest.importorskip("langchain_anthropic")
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
        c = self._config("custom:minimax-m3:https://opencode.ai/zen/go/v1/messages")
        assert "anthropic_api_key" not in c


class TestCatalogProviderEndpoint:
    """``provider:model`` resolves the endpoint from the models.dev catalog."""

    def _config(self, model_name, provider_entry=None, **kwargs):
        model = LLMModel(
            model_name=model_name,
            instance=None,
            user_agent="klea-agent/0.0.1",
        )
        with mock.patch(
            "klea_utils.llm.get_provider_endpoint",
            return_value=provider_entry,
        ):
            return configurable(model.build_config(**kwargs))

    def test_openai_compatible_provider(self):
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "openrouter:qwen/qwen3-coder",
            ProviderEndpoint(api="https://openrouter.ai/api/v1", npm="@openrouter/x"),
        )
        assert c["model"] == "qwen/qwen3-coder"
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://openrouter.ai/api/v1"

    def test_full_endpoint_suffix_is_stripped(self):
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "bailing:some-model",
            ProviderEndpoint(
                api="https://api.tbox.cn/api/llm/v1/chat/completions",
                npm="@ai-sdk/openai-compatible",
            ),
        )
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://api.tbox.cn/api/llm/v1"
        assert c["use_responses_api"] is False

    def test_openai_npm_selects_responses(self):
        """A model served on the Responses surface (e.g. OpenCode Go)."""
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "opencode-go:muse-spark-1.3-contributor",
            ProviderEndpoint(api="https://opencode.ai/zen/go/v1", npm="@ai-sdk/openai"),
        )
        assert c["model"] == "muse-spark-1.3-contributor"
        assert c["model_provider"] == "openai"
        assert c["base_url"] == "https://opencode.ai/zen/go/v1"
        assert c["use_responses_api"] is True

    def test_google_npm_leaves_provider_to_langchain(self):
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "opencode:gemini-3.1-pro",
            ProviderEndpoint(api="https://opencode.ai/zen/v1", npm="@ai-sdk/google"),
        )
        assert c["model_provider"] == "opencode"
        assert "base_url" not in c

    def test_anthropic_provider_strips_v1(self):
        pytest.importorskip("langchain_anthropic")
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "minimax:minimax-m3",
            ProviderEndpoint(
                api="https://api.minimax.io/anthropic/v1", npm="@ai-sdk/anthropic"
            ),
        )
        assert c["model_provider"] == "anthropic"
        # /v1 stripped: the Anthropic SDK re-appends /v1/messages.
        assert c["anthropic_api_url"] == "https://api.minimax.io/anthropic"
        assert "base_url" not in c

    def test_anthropic_provider_copies_openai_key(self, monkeypatch):
        pytest.importorskip("langchain_anthropic")
        from klea_utils.models_catalog import ProviderEndpoint

        monkeypatch.setenv("OPENAI_API_KEY", "env-key")
        c = self._config(
            "minimax:minimax-m3",
            ProviderEndpoint(
                api="https://api.minimax.io/anthropic/v1", npm="@ai-sdk/anthropic"
            ),
        )
        assert c["anthropic_api_key"] == "env-key"

    def test_native_provider_without_api_unchanged(self):
        from klea_utils.models_catalog import ProviderEndpoint

        c = self._config(
            "mistral:mistral-small", ProviderEndpoint(api=None, npm="@ai-sdk/mistral")
        )
        assert c["model_provider"] == "mistral"
        assert "base_url" not in c

    def test_unknown_provider_unchanged(self):
        # No catalog entry -> LangChain resolves the provider as today.
        c = self._config("nope-xyz:some-model", None)
        assert c["model_provider"] == "nope-xyz"
        assert "base_url" not in c

    def test_explicit_custom_endpoint_wins(self):
        from klea_utils.models_catalog import ProviderEndpoint

        # A custom: model does not consult the catalog at all.
        c = self._config(
            "custom:some-model:https://my.endpoint/v1",
            ProviderEndpoint(api="https://openrouter.ai/api/v1", npm="@openrouter/x"),
        )
        assert c["base_url"] == "https://my.endpoint/v1"


class TestDisableStreaming:
    """Streaming is disabled on the model instance so usage is not inflated.

    ``astream_events`` (the graph runner) forces chat models to stream and
    LangChain's chunk merge then sums ``usage_metadata`` (langchain#30429).
    The flag must be an *instance field* (``_streaming_disabled``), not a
    per-call ``stream=False`` kwarg: ``with_structured_output`` wraps the model
    in a ``RunnableMap`` that drops call kwargs.
    """

    def test_non_huggingface_sets_disable_streaming(self):
        assert configurable(build())["disable_streaming"] is True

    def test_huggingface_sets_streaming_false(self):
        cfg = configurable(build(model_name="huggingface:org/model"))
        assert cfg["streaming"] is False
        # ``disable_streaming`` would be rerouted into ``model_kwargs`` by
        # ``from_model_id`` and sent as an inference param.
        assert "disable_streaming" not in cfg

    def test_flags_survive_provider_field_filtering(self):
        from klea_utils.llm import get_provider_allowed_fields

        assert "disable_streaming" in get_provider_allowed_fields("openai")
        assert "disable_streaming" in get_provider_allowed_fields("anthropic")
        assert "streaming" in get_provider_allowed_fields("huggingface")

    def test_huggingface_model_disables_streaming_on_the_instance(self):
        """The flags reach the built model and are honoured by the gate."""
        from langchain.chat_models.base import _init_chat_model_helper

        cfg = dict(configurable(build(model_name="huggingface:org/model")))
        cfg["huggingfacehub_api_token"] = "dummy"
        model: Any = _init_chat_model_helper(**cfg)

        assert model.streaming is False
        assert "streaming" in model.model_fields_set
        assert model._streaming_disabled() is True
        # ``disable_streaming`` must not leak into inference params.
        assert "disable_streaming" not in model.model_kwargs
        assert "disable_streaming" not in model.llm.model_kwargs
