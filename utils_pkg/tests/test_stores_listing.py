#!/usr/bin/env python3
"""Tests for the read-only store listing helpers.

Covers :func:`klea_utils.stores.listing.list_stores`,
:func:`~klea_utils.stores.listing.resolve_store_target` and
:func:`~klea_utils.stores.listing.format_store_listing` against temporary
stores JSON files: configuration order, the ``(no description)`` fallback, the
``(removed)`` markers, canonical and bare-unique target resolution, the unknown
and ambiguous target errors, and the fail-closed cases.

File: utils_pkg/tests/test_stores_listing.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from klea_utils.stores.listing import (
    DEPLOYMENT_DEFAULT_LABEL,
    NO_DESCRIPTION,
    DomainListing,
    StoreListing,
    format_store_listing,
    list_stores,
    resolve_store_target,
)
from klea_utils.stores.utils import (
    STORES_CONFIG_ENV_VAR,
    _reset_host_stores_config_path,
)

#: A valid stores configuration exercising the listing: a described domain with
#: two vector stores (one described) and one BM25 store, plus a second domain
#: with no description whose vector store reuses the name ``big`` (so a bare
#: ``big`` target is ambiguous while ``small``/``papers`` are unique).
_DOMAINS: dict[str, Any] = {
    "NeuroML": {
        "description": "NeuroML models and sources",
        "vector_stores": [
            {
                "name": "big",
                "path": "chroma:/tmp/big",
                "description": "Large collection",
            },
            {"name": "small", "path": "chroma:/tmp/small"},
        ],
        "bm25_stores": [{"name": "papers", "path": "/tmp/papers.pkl"}],
    },
    "Bare": {
        "vector_stores": [{"name": "big", "path": "chroma:/tmp/other-big"}],
    },
}


def _write_config(path: Path, domains: dict[str, Any]) -> Path:
    """Write *domains* as a stores configuration JSON file at *path*.

    :param path: Where to write the configuration.
    :param domains: The ``domains`` mapping of the configuration.
    :returns: The written path.
    """
    path.write_text(json.dumps({"domains": domains}), encoding="utf-8")
    return path


@pytest.fixture
def config(tmp_path: Path) -> Path:
    """Return the path of the sample stores configuration."""
    return _write_config(tmp_path / "stores.json", _DOMAINS)


@pytest.fixture
def listing(config: Path) -> StoreListing:
    """Return the listing for the sample configuration, asserting resolution."""
    result = list_stores(config)
    assert result is not None
    return result


@pytest.fixture(autouse=True)
def isolated_stores_env(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep the deployment-default env var and its memoised value isolated.

    ``resolve_stores_config_path`` memoises the deployment-default path in a
    module global, so a test that reads the env var must clear that memo for
    the next one.
    """
    monkeypatch.delenv(STORES_CONFIG_ENV_VAR, raising=False)
    _reset_host_stores_config_path()
    yield
    _reset_host_stores_config_path()


class TestListStores:
    """``list_stores`` snapshots the resolved configuration, read-only."""

    def test_domains_and_stores_follow_configuration_order(self, config: Path) -> None:
        """Domains and stores are listed in configuration order."""
        listing = list_stores(config)

        assert listing is not None
        assert listing.source == str(config.resolve())
        assert [domain.name for domain in listing.domains] == ["NeuroML", "Bare"]
        assert listing.identifiers() == [
            "NeuroML/big",
            "NeuroML/small",
            "NeuroML/papers",
            "Bare/big",
        ]

    def test_store_paths_and_descriptions_are_kept(self, config: Path) -> None:
        """Each store keeps its path and (optional) description."""
        listing = list_stores(config)

        assert listing is not None
        neuroml = listing.domains[0]
        assert neuroml.description == "NeuroML models and sources"
        assert [store.path for store in neuroml.stores] == [
            "chroma:/tmp/big",
            "chroma:/tmp/small",
            "/tmp/papers.pkl",
        ]
        assert [store.description for store in neuroml.stores] == [
            "Large collection",
            "",
            "",
        ]

    def test_domain_without_description_is_kept(self, config: Path) -> None:
        """A domain with no description still lists its stores."""
        listing = list_stores(config)

        assert listing is not None
        assert listing.domains[1].description == ""
        assert [store.name for store in listing.domains[1].stores] == ["big"]

    def test_deployment_default_is_used_when_no_path_is_configured(
        self, config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no per-session path the deployment default is listed."""
        monkeypatch.setenv(STORES_CONFIG_ENV_VAR, str(config))
        _reset_host_stores_config_path()

        listing = list_stores(None)

        assert listing is not None
        assert listing.source == f"{DEPLOYMENT_DEFAULT_LABEL} ({STORES_CONFIG_ENV_VAR})"
        assert listing.source == "deployment default (KLEA_STORES_CONFIG_FILE)"
        assert listing.identifiers() == [
            "NeuroML/big",
            "NeuroML/small",
            "NeuroML/papers",
            "Bare/big",
        ]

    def test_explicit_path_wins_over_the_deployment_default(
        self, tmp_path: Path, config: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A per-session path overrides the deployment-default file."""
        other = _write_config(
            tmp_path / "other.json",
            {
                "Other": {
                    "vector_stores": [{"name": "solo", "path": "chroma:/tmp/solo"}]
                }
            },
        )
        monkeypatch.setenv(STORES_CONFIG_ENV_VAR, str(other))
        _reset_host_stores_config_path()

        listing = list_stores(config)

        assert listing is not None
        assert listing.source == str(config.resolve())
        assert listing.identifiers() == [
            "NeuroML/big",
            "NeuroML/small",
            "NeuroML/papers",
            "Bare/big",
        ]

    def test_fails_closed_without_any_configuration(self) -> None:
        """Nothing configured resolves no path, so nothing is listed."""
        assert list_stores(None) is None

    def test_reading_the_listing_does_not_write_the_config_file(
        self, config: Path
    ) -> None:
        """Listing and rendering leave the configuration file untouched."""
        original = config.read_bytes()

        listing = list_stores(config)
        assert listing is not None
        format_store_listing(listing)

        assert config.read_bytes() == original
        assert list(config.parent.iterdir()) == [config]

    def test_missing_config_file_raises(self, tmp_path: Path) -> None:
        """A path that does not exist is an error, not a listing."""
        with pytest.raises(ValueError):
            list_stores(tmp_path / "nope.json")

    def test_directory_path_raises(self, tmp_path: Path) -> None:
        """A directory is not a stores configuration file."""
        directory = tmp_path / "stores.d"
        directory.mkdir()

        with pytest.raises(ValueError):
            list_stores(directory)

    def test_invalid_config_file_raises(self, tmp_path: Path) -> None:
        """A JSON file that is not a stores configuration is an error."""
        broken = tmp_path / "broken.json"
        broken.write_text("{}", encoding="utf-8")

        with pytest.raises(ValueError):
            list_stores(broken)


class TestFormatStoreListing:
    """``format_store_listing`` renders a Markdown listing with markers."""

    def test_source_line_and_store_count(self, listing: StoreListing) -> None:
        """The listing opens with the configuration source and a count."""
        text = format_store_listing(listing)

        assert text.startswith(f"Configuration: {listing.source}")
        assert "Stores (4):" in text

    def test_domains_and_store_lines(self, listing: StoreListing) -> None:
        """Each domain and store renders one Markdown line."""
        lines = format_store_listing(listing).splitlines()

        assert "`NeuroML`:" in lines
        assert "NeuroML models and sources" in lines
        assert "- `NeuroML/big`: chroma:/tmp/big - Large collection" in lines
        assert "- `NeuroML/small`: chroma:/tmp/small" in lines
        assert "- `NeuroML/papers`: /tmp/papers.pkl" in lines
        assert "- `Bare/big`: chroma:/tmp/other-big" in lines

    def test_missing_domain_description_uses_fallback(
        self, listing: StoreListing
    ) -> None:
        """A domain with no description shows the fallback line."""
        lines = format_store_listing(listing).splitlines()

        assert NO_DESCRIPTION in lines

    def test_disabled_identifiers_are_marked_removed(
        self, listing: StoreListing
    ) -> None:
        """A removed store is marked, matching identifiers case-insensitively."""
        lines = format_store_listing(listing, disabled=["neuroml/BIG"]).splitlines()

        assert "- `NeuroML/big` (removed): chroma:/tmp/big - Large collection" in lines
        assert "- `NeuroML/small`: chroma:/tmp/small" in lines
        assert "- `Bare/big`: chroma:/tmp/other-big" in lines

    def test_no_domains_reports_no_stores(self) -> None:
        """A configuration with no domains is reported, not raised."""
        text = format_store_listing(StoreListing(source="somewhere.json"))

        assert "Configuration: somewhere.json" in text
        assert "No stores configured." in text

    def test_domain_without_stores_is_listed_as_empty(self) -> None:
        """A domain that configures no store still renders a body line."""
        listing = StoreListing(
            source="somewhere.json",
            domains=(DomainListing(name="Empty"),),
        )

        lines = format_store_listing(listing).splitlines()

        assert "`Empty`:" in lines
        assert "- (no stores)" in lines


class TestResolveStoreTarget:
    """``resolve_store_target`` maps a typed name to a canonical identifier."""

    def test_canonical_identifier_matches_case_insensitively(
        self, listing: StoreListing
    ) -> None:
        """``<domain>/<store>`` resolves regardless of case."""
        assert resolve_store_target(listing, "neuroml/BIG") == "NeuroML/big"

    def test_bare_unique_store_name_resolves(self, listing: StoreListing) -> None:
        """A bare store name resolves when exactly one store carries it."""
        assert resolve_store_target(listing, "small") == "NeuroML/small"
        assert resolve_store_target(listing, "papers") == "NeuroML/papers"

    def test_ambiguous_bare_name_lists_candidates(self, listing: StoreListing) -> None:
        """A duplicated store name reports its candidates instead of guessing."""
        message = resolve_store_target(listing, "big")

        assert message not in listing.identifiers()
        assert "ambiguous" in message
        assert "`Bare/big`" in message
        assert "`NeuroML/big`" in message

    def test_unknown_target_lists_available_stores(self, listing: StoreListing) -> None:
        """An unknown name reports the available identifiers."""
        message = resolve_store_target(listing, "nope")

        assert message not in listing.identifiers()
        assert "Unknown store: nope" in message
        assert "`NeuroML/big`" in message

    def test_unknown_qualified_target_is_reported(self, listing: StoreListing) -> None:
        """An unknown store within a real domain is reported."""
        message = resolve_store_target(listing, "NeuroML/nope")

        assert message not in listing.identifiers()
        assert "Unknown store: NeuroML/nope" in message

    def test_empty_target_is_reported(self, listing: StoreListing) -> None:
        """A blank target is refused with a message."""
        assert resolve_store_target(listing, "   ") == "No store name supplied."

    def test_empty_listing_reports_no_available_stores(self) -> None:
        """An empty listing names no stores rather than rendering an empty list."""
        listing = StoreListing(source="somewhere.json")

        assert resolve_store_target(listing, "any") == (
            "Unknown store: any. Available stores: none."
        )
