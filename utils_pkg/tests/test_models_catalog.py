#!/usr/bin/env python3
"""
Tests for the models.dev catalog client.

File: tests/test_models_catalog.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from klea_utils import models_catalog

_SAMPLE_CATALOG = {
    "openai": {
        "name": "OpenAI",
        "models": {
            "gpt-4o": {
                "id": "gpt-4o",
                "limit": {"context": 128000, "output": 16384},
            },
            "no-output-limit": {
                "id": "no-output-limit",
                "limit": {"context": 1000},
            },
        },
    },
    "huggingface": {
        "name": "Hugging Face",
        "models": {
            "Qwen/Qwen3-Coder-30B-A3B-Instruct": {
                "id": "Qwen/Qwen3-Coder-30B-A3B-Instruct",
                "limit": {"context": 262144, "input": 200000, "output": 65536},
            },
        },
    },
    "openrouter": {
        "name": "OpenRouter",
        "api": "https://openrouter.ai/api/v1",
        "npm": "@openrouter/ai-sdk-provider",
        "env": ["OPENROUTER_API_KEY"],
        "models": {
            "vendor/model:free": {"id": "vendor/model:free"},
        },
    },
    "google": {
        "name": "Google",
        "npm": "@ai-sdk/google",
        "models": {
            "gemini-2.5-flash": {
                "id": "gemini-2.5-flash",
                "limit": {"context": 1048576, "output": 65536},
            },
        },
    },
    "mistral": {
        "name": "Mistral",
        "npm": "@ai-sdk/mistral",
        "models": {
            "mistral-large-latest": {"id": "mistral-large-latest"},
        },
    },
    "minimax": {
        "name": "MiniMax",
        "api": "https://api.minimax.io/anthropic/v1",
        "npm": "@ai-sdk/anthropic",
        "models": {},
    },
    "groq": {
        "name": "Groq",
        "npm": "@ai-sdk/groq",
        "models": {},
    },
    "gateway": {
        "name": "Mixed-surface gateway",
        "api": "https://gateway.example.com/v1",
        "npm": "@ai-sdk/openai-compatible",
        "models": {
            "plain-model": {"id": "plain-model"},
            "responses-model": {
                "id": "responses-model",
                "provider": {"npm": "@ai-sdk/openai"},
            },
            "claude-model": {
                "id": "claude-model",
                "provider": {"npm": "@ai-sdk/anthropic"},
            },
            "gemini-model": {
                "id": "gemini-model",
                "provider": {"npm": "@ai-sdk/google"},
            },
        },
    },
}


class TestModelsCatalog(unittest.TestCase):
    """Tests for the models.dev catalog cache and lookups."""

    def setUp(self):
        # Route the on-disk cache to a temp dir and reset the in-memory
        # lru_cache so each test starts from a known state.
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cache_path = Path(self._tmpdir.name) / "models-dev.json"
        self._path_patcher = mock.patch.object(
            models_catalog, "_disk_cache_path", return_value=self._cache_path
        )
        self._path_patcher.start()
        self.addCleanup(self._path_patcher.stop)
        self.addCleanup(models_catalog._catalog.cache_clear)
        models_catalog._catalog.cache_clear()

    def tearDown(self):
        self._tmpdir.cleanup()

    def _write_disk_cache(self, catalog=None, age_seconds=0):
        """Write a catalog to the on-disk cache, optionally aging it."""
        catalog = catalog if catalog is not None else _SAMPLE_CATALOG
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._cache_path, "w") as f:
            json.dump(catalog, f)
        if age_seconds:
            old = time.time() - age_seconds
            os.utime(self._cache_path, (old, old))

    def test_first_fetch_writes_disk_cache(self):
        """A missing cache triggers a fetch, which is mirrored to disk."""
        with mock.patch.object(
            models_catalog, "_fetch_catalog", return_value=_SAMPLE_CATALOG
        ) as fetch:
            limits = models_catalog.get_catalog_model_limits("openai", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)
        fetch.assert_called_once()
        self.assertTrue(self._cache_path.exists())

    def test_fresh_disk_cache_no_network(self):
        """A fresh on-disk cache is used without a network fetch."""
        self._write_disk_cache()
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            limits = models_catalog.get_catalog_model_limits("openai", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)
        fetch.assert_not_called()

    def test_expired_disk_cache_refetches(self):
        """An expired on-disk cache is replaced by a fresh fetch."""
        self._write_disk_cache(age_seconds=models_catalog.DISK_CACHE_TTL_SECONDS + 10)
        with mock.patch.object(
            models_catalog, "_fetch_catalog", return_value=_SAMPLE_CATALOG
        ) as fetch:
            limits = models_catalog.get_catalog_model_limits("openai", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)
        fetch.assert_called_once()

    def test_offline_no_cache_returns_none(self):
        """A fetch failure with no disk copy resolves to None, not an error."""
        with mock.patch.object(
            models_catalog, "_fetch_catalog", side_effect=RuntimeError("offline")
        ):
            self.assertIsNone(
                models_catalog.get_catalog_model_limits("openai", "gpt-4o")
            )

    def test_offline_falls_back_to_stale_disk(self):
        """A fetch failure falls back to a stale on-disk copy."""
        self._write_disk_cache(age_seconds=models_catalog.DISK_CACHE_TTL_SECONDS + 10)
        with mock.patch.object(
            models_catalog, "_fetch_catalog", side_effect=RuntimeError("offline")
        ):
            limits = models_catalog.get_catalog_model_limits("openai", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)

    def test_missing_model_returns_none(self):
        """A model absent from the catalog resolves to None."""
        self._write_disk_cache()
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            self.assertIsNone(
                models_catalog.get_catalog_model_limits("openai", "no-such-model")
            )
        fetch.assert_not_called()

    def test_provider_without_catalog_entry_returns_none(self):
        """Local providers (ollama) have no catalog entry -> None."""
        self._write_disk_cache()
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            self.assertIsNone(
                models_catalog.get_catalog_model_limits("ollama", "qwen3:0.6b")
            )
        fetch.assert_not_called()

    def test_unknown_provider_returns_none(self):
        """An unknown provider is passed through and simply misses."""
        self._write_disk_cache()
        self.assertIsNone(
            models_catalog.get_catalog_model_limits("not-a-provider", "gpt-4o")
        )

    def test_custom_provider_maps_to_openai(self):
        """custom: maps to the openai catalog entry, mirroring build_config."""
        self._write_disk_cache()
        limits = models_catalog.get_catalog_model_limits("custom", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)

    def test_context_input_output_limits(self):
        """All defined limit fields are returned in ModelLimits."""
        self._write_disk_cache()
        limits = models_catalog.get_catalog_model_limits(
            "huggingface", "Qwen/Qwen3-Coder-30B-A3B-Instruct"
        )
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.context, 262144)
        self.assertEqual(limits.input, 200000)
        self.assertEqual(limits.output, 65536)

    def test_missing_output_field(self):
        """Models without an output limit expose it as None."""
        self._write_disk_cache()
        limits = models_catalog.get_catalog_model_limits("openai", "no-output-limit")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.context, 1000)
        self.assertIsNone(limits.input)
        self.assertIsNone(limits.output)

    def test_fetch_uses_configured_url(self):
        """The catalog URL honours the KLEA_MODELS_DEV_URL override."""
        mock_resp = mock.Mock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = _SAMPLE_CATALOG
        with (
            mock.patch("httpx.get", return_value=mock_resp) as get,
            mock.patch.dict(
                "os.environ",
                {"KLEA_MODELS_DEV_URL": "https://mirror.example/api.json"},
            ),
        ):
            models_catalog._catalog.cache_clear()
            limits = models_catalog.get_catalog_model_limits("openai", "gpt-4o")
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.output, 16384)
        get.assert_called_once()
        args, kwargs = get.call_args
        self.assertEqual(args[0], "https://mirror.example/api.json")
        self.assertEqual(kwargs["timeout"], models_catalog.FETCH_TIMEOUT_SECONDS)


_CAPABILITY_CATALOG = {
    "openai": {
        "name": "OpenAI",
        "models": {
            "gpt-4o": {
                "id": "gpt-4o",
                "temperature": True,
                "reasoning": False,
                "tool_call": True,
                "attachment": True,
                "structured_output": True,
                "status": "stable",
            },
            "gpt-6-sol": {
                "id": "gpt-6-sol",
                "temperature": False,
                "reasoning": True,
                "tool_call": True,
                "attachment": True,
                "structured_output": True,
                "status": "beta",
            },
            "gpt-5.6-sol": {
                "id": "gpt-5.6-sol",
                "temperature": False,
                "reasoning": True,
                "reasoning_options": [
                    {
                        "type": "effort",
                        "values": [
                            "none",
                            "low",
                            "medium",
                            "high",
                            "xhigh",
                            "max",
                        ],
                    },
                ],
                "tool_call": True,
                "status": "beta",
            },
        },
    },
    "anthropic": {
        "name": "Anthropic",
        "models": {
            "claude-opus-5": {
                "id": "claude-opus-5",
                "temperature": False,
                "reasoning": True,
                "tool_call": True,
                "status": "stable",
            },
        },
    },
    "modelis": {
        "name": "Modelis",
        "models": {
            "gemini-2.5-flash": {
                "id": "gemini-2.5-flash",
                "temperature": True,
                "reasoning": True,
                "reasoning_options": [
                    {"type": "toggle"},
                    {"type": "budget_tokens"},
                ],
                "tool_call": True,
                "status": "stable",
            },
        },
    },
}


def _iter_reasoning_options(options):
    """Normalise reasoning options into dicts with type/values keys."""
    if isinstance(options, dict):
        for name, value in options.items():
            if isinstance(value, (list, tuple)):
                yield {"type": str(name), "values": [str(item) for item in value]}
            else:
                yield {"type": str(name)}
        return
    for option in options or []:
        if isinstance(option, dict):
            yield option
        else:
            yield {"type": str(option)}


def _reasoning_option_types(options):
    """Return the set of reasoning option types advertised for a model."""
    return {str(option.get("type", "")) for option in _iter_reasoning_options(options)}


def _reasoning_option_values(options):
    """Return the flattened values advertised by a model's reasoning options."""
    values = []
    for option in _iter_reasoning_options(options):
        values.extend(str(value) for value in option.get("values", []) or [])
    return values


class TestModelCapabilities(unittest.TestCase):
    """Tests for get_catalog_model_capabilities (offline catalog reads)."""

    def setUp(self):
        # Route the on-disk cache to a temp dir, seed it with the capability
        # catalog, and reset the in-memory lru_cache so each test starts from
        # a known state without touching the network.
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self._cache_path = Path(self._tmpdir.name) / "models-dev.json"
        path_patcher = mock.patch.object(
            models_catalog, "_disk_cache_path", return_value=self._cache_path
        )
        path_patcher.start()
        self.addCleanup(path_patcher.stop)
        self.addCleanup(models_catalog._catalog.cache_clear)
        models_catalog._catalog.cache_clear()
        self._cache_path.write_text(json.dumps(_CAPABILITY_CATALOG), encoding="utf-8")

    def test_temperature_false_models(self):
        """Models that reject the temperature parameter report False."""
        for provider, model_name in (
            ("openai", "gpt-6-sol"),
            ("anthropic", "claude-opus-5"),
        ):
            with self.subTest(provider=provider, model_name=model_name):
                with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
                    caps = models_catalog.get_catalog_model_capabilities(
                        provider, model_name
                    )
                fetch.assert_not_called()
                self.assertIsNotNone(caps)
                assert caps is not None
                self.assertFalse(caps.temperature)

    def test_temperature_true_model(self):
        """Models that accept the temperature parameter report True."""
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            caps = models_catalog.get_catalog_model_capabilities("openai", "gpt-4o")
        fetch.assert_not_called()
        self.assertIsNotNone(caps)
        assert caps is not None
        self.assertTrue(caps.temperature)

    def test_effort_reasoning_options(self):
        """An effort-enum model exposes the full effort ladder."""
        caps = models_catalog.get_catalog_model_capabilities("openai", "gpt-5.6-sol")
        self.assertIsNotNone(caps)
        assert caps is not None
        self.assertTrue(caps.reasoning)
        self.assertIn("effort", _reasoning_option_types(caps.reasoning_options))
        values = _reasoning_option_values(caps.reasoning_options)
        for expected in ("none", "low", "medium", "high", "xhigh", "max"):
            self.assertIn(expected, values)

    def test_toggle_and_budget_reasoning_options(self):
        """A model may advertise both toggle and budget_tokens options."""
        caps = models_catalog.get_catalog_model_capabilities(
            "modelis", "gemini-2.5-flash"
        )
        self.assertIsNotNone(caps)
        assert caps is not None
        self.assertTrue(caps.reasoning)
        option_types = _reasoning_option_types(caps.reasoning_options)
        self.assertIn("toggle", option_types)
        self.assertIn("budget_tokens", option_types)

    def test_non_reasoning_model(self):
        """A non-reasoning model reports reasoning False and no options."""
        caps = models_catalog.get_catalog_model_capabilities("openai", "gpt-4o")
        self.assertIsNotNone(caps)
        assert caps is not None
        self.assertFalse(caps.reasoning)
        self.assertEqual(list(caps.reasoning_options or []), [])

    def test_all_capability_fields(self):
        """The full capability record is exposed on the accessor result."""
        caps = models_catalog.get_catalog_model_capabilities("openai", "gpt-6-sol")
        self.assertIsNotNone(caps)
        assert caps is not None
        self.assertFalse(caps.temperature)
        self.assertTrue(caps.reasoning)
        self.assertTrue(caps.tool_call)
        self.assertTrue(caps.structured_output)
        self.assertTrue(caps.attachment)
        self.assertEqual(caps.status, "beta")

    def test_unknown_model_returns_none(self):
        """A model absent from the catalog resolves to None."""
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            self.assertIsNone(
                models_catalog.get_catalog_model_capabilities("openai", "no-such-model")
            )
        fetch.assert_not_called()

    def test_unknown_provider_returns_none(self):
        """An unknown provider is passed through and simply misses."""
        self.assertIsNone(
            models_catalog.get_catalog_model_capabilities("not-a-provider", "gpt-4o")
        )

    def test_ollama_provider_returns_none(self):
        """Local providers (ollama) have no catalog entry -> None."""
        with mock.patch.object(models_catalog, "_fetch_catalog") as fetch:
            self.assertIsNone(
                models_catalog.get_catalog_model_capabilities("ollama", "qwen3:0.6b")
            )
        fetch.assert_not_called()

    def test_catalog_failure_returns_none_and_warns(self):
        """A catalog load failure logs a warning and yields None."""
        with (
            mock.patch.object(
                models_catalog, "_catalog", side_effect=RuntimeError("offline")
            ),
            self.assertLogs(level="WARNING"),
        ):
            caps = models_catalog.get_catalog_model_capabilities("openai", "gpt-4o")
        self.assertIsNone(caps)


class TestEndpointModelLimits(unittest.TestCase):
    """Tests for probe_endpoint_model_limits (live OpenAI-compatible probe)."""

    def setUp(self):
        self.addCleanup(models_catalog._ENDPOINT_LIMITS_CACHE.clear)
        models_catalog._ENDPOINT_LIMITS_CACHE.clear()

    def _resp(self, payload):
        mock_resp = mock.Mock()
        mock_resp.status_code = 200
        mock_resp.raise_for_status.return_value = None
        mock_resp.json.return_value = payload
        return mock_resp

    def test_returns_context_from_max_model_len(self):
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with mock.patch("httpx.get", return_value=self._resp(payload)) as get:
            limits = models_catalog.probe_endpoint_model_limits(
                "openai", "Qwen", "https://example.com/v1", "secret"
            )
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.context, 262144)
        self.assertIsNone(limits.output)
        self.assertIsNone(limits.input)
        get.assert_called_once()
        args, kwargs = get.call_args
        self.assertEqual(args[0], "https://example.com/v1/models")
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret")

    def test_caches_after_first_fetch(self):
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with mock.patch("httpx.get", return_value=self._resp(payload)) as get:
            models_catalog.probe_endpoint_model_limits(
                "openai", "Qwen", "https://example.com/v1"
            )
            models_catalog.probe_endpoint_model_limits(
                "openai", "Qwen", "https://example.com/v1"
            )
        get.assert_called_once()

    def test_native_provider_with_base_url_is_probed(self):
        """A non-openai provider with a base_url is probed (relaxed gate)."""
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with mock.patch("httpx.get", return_value=self._resp(payload)) as get:
            limits = models_catalog.probe_endpoint_model_limits(
                "mistral", "Qwen", "https://api.mistral.ai/v1"
            )
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.context, 262144)
        get.assert_called_once()
        args, _kwargs = get.call_args
        self.assertEqual(args[0], "https://api.mistral.ai/v1/models")

    def test_no_base_url_returns_none(self):
        with mock.patch("httpx.get") as get:
            self.assertIsNone(
                models_catalog.probe_endpoint_model_limits("openai", "Qwen", None)
            )
        get.assert_not_called()

    def test_missing_model_returns_none(self):
        payload = {"data": [{"id": "Other", "max_model_len": 1000}]}
        with mock.patch("httpx.get", return_value=self._resp(payload)):
            self.assertIsNone(
                models_catalog.probe_endpoint_model_limits(
                    "openai", "Qwen", "https://example.com/v1"
                )
            )

    def test_http_error_returns_none(self):
        mock_resp = mock.Mock()
        mock_resp.raise_for_status.side_effect = RuntimeError("boom")
        with mock.patch("httpx.get", return_value=mock_resp):
            self.assertIsNone(
                models_catalog.probe_endpoint_model_limits(
                    "openai", "Qwen", "https://example.com/v1"
                )
            )

    def test_network_error_returns_none(self):
        with mock.patch("httpx.get", side_effect=RuntimeError("offline")):
            self.assertIsNone(
                models_catalog.probe_endpoint_model_limits(
                    "openai", "Qwen", "https://example.com/v1"
                )
            )

    def test_non_int_max_model_len_returns_none(self):
        payload = {"data": [{"id": "Qwen", "max_model_len": "large"}]}
        with mock.patch("httpx.get", return_value=self._resp(payload)):
            self.assertIsNone(
                models_catalog.probe_endpoint_model_limits(
                    "openai", "Qwen", "https://example.com/v1"
                )
            )

    def test_env_api_key_fallback_when_no_explicit_key(self):
        """A missing explicit key falls back to the {PROVIDER}_API_KEY env var."""
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with (
            mock.patch("httpx.get", return_value=self._resp(payload)) as get,
            mock.patch.dict(
                "os.environ", {"OPENAI_API_KEY": "env-secret"}, clear=False
            ),
        ):
            limits = models_catalog.probe_endpoint_model_limits(
                "openai", "Qwen", "https://example.com/v1"
            )
        self.assertIsNotNone(limits)
        assert limits is not None
        self.assertEqual(limits.context, 262144)
        _args, kwargs = get.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer env-secret")

    def test_explicit_key_wins_over_env(self):
        """An explicit api_key overrides the env var."""
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with (
            mock.patch("httpx.get", return_value=self._resp(payload)) as get,
            mock.patch.dict(
                "os.environ", {"OPENAI_API_KEY": "env-secret"}, clear=False
            ),
        ):
            models_catalog.probe_endpoint_model_limits(
                "openai", "Qwen", "https://example.com/v1", "explicit-secret"
            )
        _args, kwargs = get.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer explicit-secret")

    def test_env_key_derived_from_provider(self):
        """The env var name is derived from the provider (e.g. MISTRAL_API_KEY)."""
        payload = {"data": [{"id": "Qwen", "max_model_len": 262144}]}
        with (
            mock.patch("httpx.get", return_value=self._resp(payload)) as get,
            mock.patch.dict(
                "os.environ", {"MISTRAL_API_KEY": "mistral-secret"}, clear=False
            ),
        ):
            models_catalog.probe_endpoint_model_limits(
                "mistralai", "Qwen", "https://api.mistral.ai/v1"
            )
        _args, kwargs = get.call_args
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer mistral-secret")


class TestProviderApiKeyEnv(unittest.TestCase):
    """Tests for get_provider_api_key_env (provider -> API key env var)."""

    def test_convention_and_aliases(self):
        assert models_catalog.get_provider_api_key_env("openai") == "OPENAI_API_KEY"
        assert models_catalog.get_provider_api_key_env("mistralai") == "MISTRAL_API_KEY"
        # HuggingFace reads HF_TOKEN, not HUGGINGFACE_API_KEY.
        assert models_catalog.get_provider_api_key_env("huggingface") == "HF_TOKEN"
        assert models_catalog.get_provider_api_key_env("HuggingFace") == "HF_TOKEN"


class TestProviderEndpoint(unittest.TestCase):
    """Tests for get_provider_endpoint (provider -> api + npm)."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cache_path = Path(self._tmpdir.name) / "models-dev.json"
        self._path_patcher = mock.patch.object(
            models_catalog, "_disk_cache_path", return_value=self._cache_path
        )
        self._path_patcher.start()
        self.addCleanup(self._path_patcher.stop)
        self.addCleanup(models_catalog._catalog.cache_clear)
        models_catalog._catalog.cache_clear()
        with open(self._cache_path, "w") as f:
            json.dump(_SAMPLE_CATALOG, f)

    def tearDown(self):
        self._tmpdir.cleanup()

    def test_openai_compatible_provider(self):
        entry = models_catalog.get_provider_endpoint("openrouter")
        assert entry is not None
        self.assertEqual(entry.api, "https://openrouter.ai/api/v1")
        self.assertEqual(entry.npm, "@openrouter/ai-sdk-provider")

    def test_anthropic_provider(self):
        entry = models_catalog.get_provider_endpoint("minimax")
        assert entry is not None
        self.assertEqual(entry.npm, "@ai-sdk/anthropic")

    def test_native_provider_without_api(self):
        entry = models_catalog.get_provider_endpoint("groq")
        assert entry is not None
        self.assertIsNone(entry.api)
        self.assertEqual(entry.npm, "@ai-sdk/groq")

    def test_unknown_provider_returns_none(self):
        self.assertIsNone(models_catalog.get_provider_endpoint("nope-xyz"))

    def test_per_model_npm_override(self):
        """A model's provider.npm override wins over the provider default."""
        entry = models_catalog.get_provider_endpoint("gateway", "responses-model")
        assert entry is not None
        self.assertEqual(entry.npm, "@ai-sdk/openai")
        self.assertEqual(entry.api, "https://gateway.example.com/v1")

    def test_model_without_override_uses_provider_npm(self):
        entry = models_catalog.get_provider_endpoint("gateway", "plain-model")
        assert entry is not None
        self.assertEqual(entry.npm, "@ai-sdk/openai-compatible")

    def test_unknown_model_uses_provider_npm(self):
        entry = models_catalog.get_provider_endpoint("gateway", "not-a-model")
        assert entry is not None
        self.assertEqual(entry.npm, "@ai-sdk/openai-compatible")

    def test_offline_returns_none(self):
        models_catalog._catalog.cache_clear()
        self._cache_path.unlink()
        with mock.patch.object(
            models_catalog, "_fetch_catalog", side_effect=RuntimeError("no net")
        ):
            self.assertIsNone(models_catalog.get_provider_endpoint("openrouter"))


class TestCatalogueLists(unittest.TestCase):
    """Tests for the provider/model lists used by the model selection UIs."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._cache_path = Path(self._tmpdir.name) / "models-dev.json"
        self._path_patcher = mock.patch.object(
            models_catalog, "_disk_cache_path", return_value=self._cache_path
        )
        self._path_patcher.start()
        self.addCleanup(self._path_patcher.stop)
        self.addCleanup(models_catalog._catalog.cache_clear)
        models_catalog._catalog.cache_clear()
        with open(self._cache_path, "w") as f:
            json.dump(_SAMPLE_CATALOG, f)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _go_offline(self):
        """Drop the disk cache and make the fetch fail."""
        models_catalog._catalog.cache_clear()
        self._cache_path.unlink()
        patcher = mock.patch.object(
            models_catalog, "_fetch_catalog", side_effect=RuntimeError("no net")
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_providers_include_catalog_ollama_and_custom(self):
        providers = models_catalog.list_catalog_providers()
        self.assertEqual(providers, sorted(providers))
        for provider in ("openai", "openrouter", "huggingface", "ollama", "custom"):
            self.assertIn(provider, providers)

    def test_google_listed_as_google_genai(self):
        """The catalog's google key is listed under the Klea provider id."""
        providers = models_catalog.list_catalog_providers()
        self.assertIn("google_genai", providers)
        self.assertNotIn("google", providers)

    def test_mistral_listed_as_mistralai(self):
        providers = models_catalog.list_catalog_providers()
        self.assertIn("mistralai", providers)
        self.assertNotIn("mistral", providers)

    def test_renamed_providers_map_back_to_catalog(self):
        """Every renamed provider resolves back to its catalog key.

        Otherwise picking it in the UI would load no model suggestions.
        """
        for catalog_key, klea_id in models_catalog._KLEA_PROVIDER_IDS.items():
            with self.subTest(klea_id=klea_id):
                self.assertEqual(
                    models_catalog._catalog_provider_key(klea_id), catalog_key
                )

    def test_providers_offline_keeps_ollama_and_custom(self):
        """Offline, the non-catalog providers can still be picked."""
        self._go_offline()
        self.assertEqual(models_catalog.list_catalog_providers(), ["custom", "ollama"])

    def test_models_for_provider(self):
        self.assertEqual(
            models_catalog.list_catalog_models("openai"),
            ["gpt-4o", "no-output-limit"],
        )

    def test_models_for_google_genai(self):
        """The Klea provider id maps back to the catalog key."""
        self.assertEqual(
            models_catalog.list_catalog_models("google_genai"), ["gemini-2.5-flash"]
        )

    def test_models_for_mistralai(self):
        self.assertEqual(
            models_catalog.list_catalog_models("mistralai"), ["mistral-large-latest"]
        )

    def test_openrouter_model_ids_with_colon_kept(self):
        """OpenRouter model ids can include a tag like :free."""
        self.assertEqual(
            models_catalog.list_catalog_models("openrouter"), ["vendor/model:free"]
        )

    def test_non_catalog_providers_have_no_models(self):
        """ollama and custom models are free text (custom is not openai's list)."""
        self.assertEqual(models_catalog.list_catalog_models("ollama"), [])
        self.assertEqual(models_catalog.list_catalog_models("custom"), [])

    def test_unknown_provider_has_no_models(self):
        self.assertEqual(models_catalog.list_catalog_models("nope-xyz"), [])

    def test_models_offline_returns_empty(self):
        self._go_offline()
        self.assertEqual(models_catalog.list_catalog_models("openai"), [])


if __name__ == "__main__":
    unittest.main()
