#!/usr/bin/env python3
"""
Read-only listing of the configured stores.

Frontend-neutral helpers used by the TUI ``/stores`` command: resolve the
stores configuration file for this session, snapshot the configured domains
and their stores, resolve a user-supplied store target to its canonical
``<domain>/<store>`` identifier, and render the listing as Markdown.

Nothing here writes: the module only reads (and validates) the stores
configuration through :func:`klea_utils.stores.utils.resolve_stores_config_path`
and :func:`klea_utils.stores.utils.load_retriever_config`.

File: klea_utils/stores/listing.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from klea_utils.stores.config import PerDomainConfig, StoreInfo
from klea_utils.stores.utils import (
    STORES_CONFIG_ENV_VAR,
    load_retriever_config,
    resolve_stores_config_path,
)

logger = logging.getLogger(__name__)

#: Label used in :attr:`StoreListing.source` when the configuration comes from
#: the deployment default (:data:`~klea_utils.stores.utils.STORES_CONFIG_ENV_VAR`)
#: rather than from an explicit per-session path.
DEPLOYMENT_DEFAULT_LABEL = "deployment default"

#: Fallback shown for a domain that carries no description.
NO_DESCRIPTION = "(no description)"

__all__ = [
    "DEPLOYMENT_DEFAULT_LABEL",
    "NO_DESCRIPTION",
    "DomainListing",
    "StoreEntry",
    "StoreListing",
    "format_store_listing",
    "list_stores",
    "resolve_store_target",
]


@dataclass(frozen=True)
class StoreEntry:
    """One configured store in a :class:`StoreListing`.

    :param domain: Name of the domain the store belongs to.
    :param name: The store's configured name (unique within its domain).
    :param path: The configured store path or URI.
    :param description: Optional human-readable note; empty when unset.
    """

    domain: str
    name: str
    path: str
    description: str = ""

    @property
    def identifier(self) -> str:
        """Return the canonical ``<domain>/<store>`` identifier."""
        return f"{self.domain}/{self.name}"


@dataclass(frozen=True)
class DomainListing:
    """One configured domain in a :class:`StoreListing`.

    :param name: The domain's configured name.
    :param description: The domain's configured description; empty when unset.
    :param vector_stores: The domain's vector stores, in configuration order.
    :param bm25_stores: The domain's BM25 stores, in configuration order.
    """

    name: str
    description: str = ""
    vector_stores: tuple[StoreEntry, ...] = ()
    bm25_stores: tuple[StoreEntry, ...] = ()

    @property
    def stores(self) -> tuple[StoreEntry, ...]:
        """Return every store of this domain, vector stores first."""
        return (*self.vector_stores, *self.bm25_stores)


@dataclass(frozen=True)
class StoreListing:
    """A read-only snapshot of a stores configuration.

    :param source: Where the configuration came from: the absolute path of the
        resolved file, or a deployment-default label when the file was named by
        the process environment rather than by the session.
    :param domains: The configured domains, in configuration order.
    """

    source: str
    domains: tuple[DomainListing, ...] = ()

    @property
    def stores(self) -> tuple[StoreEntry, ...]:
        """Return every store across all domains, in configuration order."""
        return tuple(store for domain in self.domains for store in domain.stores)

    def identifiers(self) -> list[str]:
        """Return the canonical identifiers of every configured store."""
        return [store.identifier for store in self.stores]


def _store_entry(domain_name: str, store: StoreInfo) -> StoreEntry:
    """Return the :class:`StoreEntry` for *store* in *domain_name*.

    Duck-typed on ``description`` (read with :func:`getattr`) so an older
    installed configuration schema without the field still works.

    :param domain_name: Name of the domain the store belongs to.
    :param store: The configured store.
    :returns: The listing entry.
    """
    return StoreEntry(
        domain=domain_name,
        name=store.name,
        path=store.path,
        description=str(getattr(store, "description", "") or ""),
    )


def _domain_listing(name: str, domain: PerDomainConfig) -> DomainListing:
    """Return the :class:`DomainListing` for *domain*.

    :param name: The domain's configured name.
    :param domain: The domain's configuration block.
    :returns: The listing entry.
    """
    return DomainListing(
        name=name,
        description=str(getattr(domain, "description", "") or ""),
        vector_stores=tuple(
            _store_entry(name, store) for store in domain.vector_stores
        ),
        bm25_stores=tuple(_store_entry(name, store) for store in domain.bm25_stores),
    )


def list_stores(configured: str | Path | None = None) -> StoreListing | None:
    """Return a read-only listing of the stores configuration.

    The configuration file is resolved with
    :func:`~klea_utils.stores.utils.resolve_stores_config_path` (the explicit
    *configured* path, else the deployment default named by
    :data:`~klea_utils.stores.utils.STORES_CONFIG_ENV_VAR`) and loaded with
    :func:`~klea_utils.stores.utils.load_retriever_config`.  When neither
    source names a file the helper fails closed and returns ``None``.

    :param configured: Stores-configuration path for this session, if any.
    :returns: The listing, or ``None`` when no configuration resolves.
    :raises ValueError: When the resolved configuration is unusable (missing,
        not a regular file, or not a valid stores configuration).
    """
    path = resolve_stores_config_path(configured)
    if path is None:
        logger.debug("no stores configuration resolved; nothing to list")
        return None
    config = load_retriever_config(path)
    if configured is None:
        source = f"{DEPLOYMENT_DEFAULT_LABEL} ({STORES_CONFIG_ENV_VAR})"
    else:
        source = str(path)
    domains = tuple(
        _domain_listing(name, domain) for name, domain in config.domains.items()
    )
    logger.debug(
        f"store listing: {source = } domains={[d.name for d in domains]} "
        f"stores={len(listing_stores_count(domains))}"
    )
    return StoreListing(source=source, domains=domains)


def listing_stores_count(domains: Iterable[DomainListing]) -> list[StoreEntry]:
    """Return every store across *domains*, in configuration order.

    :param domains: The domain listings.
    :returns: The flattened store entries.
    """
    return [store for domain in domains for store in domain.stores]


def resolve_store_target(listing: StoreListing, requested: str) -> str:
    """Resolve *requested* to a canonical store identifier, or an error message.

    A ``<domain>/<store>`` identifier matches case-insensitively; a bare
    ``<store>`` name is accepted only when exactly one configured store carries
    it.  An unknown target returns a message listing the available
    identifiers, and an ambiguous bare name returns a message listing the
    candidate identifiers.

    Callers tell a resolved target from an error by testing the return value
    against :meth:`StoreListing.identifiers`.

    :param listing: The current store listing.
    :param requested: The target the user typed.
    :returns: The canonical ``<domain>/<store>`` identifier, or an error
        message.
    """
    text = (requested or "").strip()
    if not text:
        return "No store name supplied."
    by_identifier = {
        store.identifier.lower(): store.identifier for store in listing.stores
    }
    resolved = by_identifier.get(text.lower())
    if resolved is not None:
        return resolved
    if "/" not in text:
        matches = sorted(
            {
                store.identifier
                for store in listing.stores
                if store.name.lower() == text.lower()
            }
        )
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            candidates = ", ".join(f"`{match}`" for match in matches)
            return (
                f"Store name {text!r} is ambiguous: it matches {candidates}. "
                "Use <domain>/<store>."
            )
    available = ", ".join(f"`{name}`" for name in listing.identifiers()) or "none"
    return f"Unknown store: {text}. Available stores: {available}."


def format_store_listing(listing: StoreListing, disabled: Iterable[str] = ()) -> str:
    """Return the user-facing store listing for ``/stores``.

    The reply is rendered as Markdown by the frontends, so domain and store
    names are code spans (a ``_`` in a name is not read as emphasis) and blank
    lines set the sections apart so the lines are not joined into one
    paragraph.  A store whose canonical identifier appears in *disabled* is
    marked `` (removed)``.

    :param listing: The store listing to render.
    :param disabled: Canonical identifiers removed for this session.
    :returns: The rendered listing.
    """
    disabled_names = {str(name).strip().lower() for name in disabled}
    lines = [f"Configuration: {listing.source}"]
    if not listing.domains:
        lines.extend(["", "No stores configured."])
        return "\n".join(lines)
    lines.extend(["", f"Stores ({len(listing.stores)}):"])
    for domain in listing.domains:
        description = domain.description.strip() or NO_DESCRIPTION
        lines.extend(["", f"`{domain.name}`:", description, ""])
        stores = domain.stores
        if not stores:
            lines.append("- (no stores)")
            continue
        for store in stores:
            marker = " (removed)" if store.identifier.lower() in disabled_names else ""
            line = f"- `{store.identifier}`{marker}: {store.path}"
            note = store.description.strip()
            if note:
                line += f" - {note}"
            lines.append(line)
    return "\n".join(lines)
