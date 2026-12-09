#!/usr/bin/env python3
"""
Field-level provenance for bibliographic metadata.

Each metadata field can be traced back to the extraction tier that produced
it.  This module collapses a per-field ``{field: label}`` map into a compact
``_provenance`` block that is safe to serialize into a store, and reads it
back for callers that want to explain where a field came from.

File: klea_utils/biblio/provenance.py

Copyright 2026 Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

#: Metadata key carrying the collapsed provenance block.
PROVENANCE_KEY = "_provenance"

#: Internal metadata key holding the raw ``field -> label`` map produced by
#: the extraction cascade before it is collapsed into :data:`PROVENANCE_KEY`.
FIELD_SOURCE_KEY = "_field_sources"

#: Schema version stamped into every provenance block.
PROVENANCE_VERSION = 1

#: The only labels a field's provenance may carry: one per extraction tier,
#: so the block names the process that produced a field.
SOURCE_LABELS = frozenset(
    {
        "doi",
        "pdfmeta",
        "docling",
        "layout-regex",
        "regex",
        "chunk-heading",
        "filename-stem",
        "bibtex",
        "unknown",
    }
)

#: Extraction tier label (as recorded in ``_sources``) -> provenance label.
TIER_TO_LABEL: dict[str, str] = {
    "doi-service": "doi",
    "pdf-info": "pdfmeta",
    "docling": "docling",
    "layout-regex": "layout-regex",
    "regex": "regex",
    "chunk-heading": "chunk-heading",
    "filename-stem": "filename-stem",
    "bibtex": "bibtex",
}

#: A ``url_<n>`` key produced by splitting a ``urls`` list.
_URL_INDEX_RE = re.compile(r"^url_\d+$")

__all__ = [
    "FIELD_SOURCE_KEY",
    "PROVENANCE_KEY",
    "PROVENANCE_VERSION",
    "SOURCE_LABELS",
    "TIER_TO_LABEL",
    "build_provenance_block",
    "get_field_provenance",
    "label_for_tier",
]


def label_for_tier(tier: str) -> str:
    """Return the provenance label for an extraction *tier*.

    Unknown tiers map to ``"unknown"`` so a newly added tier never breaks
    the block; it simply carries no more specific provenance.

    :param tier: Extraction tier label (e.g. ``"doi-service"``)
    :returns: One of :data:`SOURCE_LABELS`
    """
    label = TIER_TO_LABEL.get(tier)
    if isinstance(label, str) and label in SOURCE_LABELS:
        return label
    return "unknown"


def _valid_label(label: Any) -> str:
    """Coerce *label* to a value in :data:`SOURCE_LABELS`.

    Anything unrecognised collapses to ``"unknown"``; the field is kept so
    the caller still knows the field was populated.
    """
    if isinstance(label, str) and label in SOURCE_LABELS:
        return label
    return "unknown"


def _derived_source_field(field: str) -> str | None:
    """Return the field a derived metadata key inherits its label from.

    ``url_doi`` is derived from ``doi`` and ``url_<n>`` keys are derived by
    splitting ``urls``.
    """
    if field == "url_doi":
        return "doi"
    if _URL_INDEX_RE.match(field):
        return "urls"
    return None


def _inherit_derived_labels(fields: dict[str, str]) -> None:
    """Fill derived-key labels in *fields* from the fields they derive from.

    ``url_doi`` is deterministic from ``doi``, so it is added when ``doi``
    is present and inherits its label.  A ``url_<n>`` key without a specific
    label inherits the ``urls`` label.
    """
    doi_label = fields.get("doi")
    if doi_label is not None and (
        "url_doi" not in fields or fields["url_doi"] == "unknown"
    ):
        fields["url_doi"] = doi_label

    urls_label = fields.get("urls")
    if urls_label is not None:
        for field in list(fields):
            if _URL_INDEX_RE.match(field) and fields[field] == "unknown":
                fields[field] = urls_label


def build_provenance_block(field_sources: dict[str, Any]) -> dict[str, Any]:
    """Collapse a per-field source map into a provenance block.

    *field_sources* maps a metadata field name to the label of the tier
    that produced it (see :func:`label_for_tier`).  Internal keys (those
    starting with ``_``, e.g. ``_metadata_complete``/``_sources``) are
    dropped, values are restricted to :data:`SOURCE_LABELS`, and derived
    keys inherit their label from the field they were built from
    (``url_doi`` from ``doi``, ``url_<n>`` from ``urls``).

    :param field_sources: ``{field_name: label}`` mapping
    :returns: ``{"version": PROVENANCE_VERSION, "fields": {field: label}}``
    """
    fields: dict[str, str] = {}
    if isinstance(field_sources, dict):
        for field, label in field_sources.items():
            if not isinstance(field, str) or not field or field.startswith("_"):
                continue
            fields[field] = _valid_label(label)

    _inherit_derived_labels(fields)

    logger.debug(f"built provenance block: {fields = }")
    return {"version": PROVENANCE_VERSION, "fields": fields}


def get_field_provenance(metadata: Any) -> dict[str, str]:
    """Return the ``field -> label`` mapping from *metadata*'s provenance.

    Reads :data:`PROVENANCE_KEY` from *metadata*.  A missing block, a block
    of the wrong shape, or a non-dict *metadata* all yield an empty mapping,
    and labels outside :data:`SOURCE_LABELS` are filtered out.  This never
    raises, so it is safe to call on untrusted or partially-populated
    metadata.

    :param metadata: Metadata dict that may carry a provenance block
    :returns: ``{field_name: label}`` (empty when unavailable)
    """
    try:
        if not isinstance(metadata, dict):
            return {}
        block = metadata.get(PROVENANCE_KEY)
        if not isinstance(block, dict):
            return {}
        fields = block.get("fields")
        if not isinstance(fields, dict):
            return {}
        return {
            field: label
            for field, label in fields.items()
            if isinstance(field, str)
            and isinstance(label, str)
            and label in SOURCE_LABELS
        }
    except Exception:  # pragma: no cover - defensive, must never raise
        logger.warning(
            f"Could not read the provenance block; treating it as absent\n"
            f"{metadata = }",
            exc_info=True,
        )
        return {}
