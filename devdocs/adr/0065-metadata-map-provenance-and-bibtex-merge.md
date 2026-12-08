# 0065: Metadata-map field provenance and BibTeX merge

- Status: accepted
- Date: 2026-12-08
- Deciders: project maintainers
- Consulted: -
- Informed: -

## Context and problem statement

The bibliographic extraction cascade in `klea_utils/biblio/extract.py` merges
several tiers (`doi-service`, `pdf-info`, `docling`, `layout-regex`, `regex`)
by gap-filling: the most authoritative tier that has a value for a field wins.
The merge already records which tiers contributed (`_sources`), but nothing
records which tier produced an individual field. A researcher reviewing
`metadata-map.template.json` therefore cannot tell whether a `year` came from a
DOI record or from a regex over the first page, and a wrong value cannot be
traced back to the tier that should be fixed.

A second, related need is planned for Phase 2: importing metadata from a
BibTeX file (`map-bib`). That import has to decide which map entry a BibTeX
record belongs to, and it has to stay compatible with the block introduced
here.

## Decision outcome

### Provenance block

The extraction merge records a per-field label map in `_field_sources`
(`{field_name: label}`, with `url_doi` inherited from `doi` and `url_<n>`
inherited from `urls`). The ingestion pipeline collapses that map into a single
versioned block written to the `DEFAULT` entry of the metadata map:

```json
"_provenance": {
  "version": 1,
  "fields": {"title": "pdftext", "year": "pdfmeta", "doi": "doi"}
}
```

`_field_sources` itself stays internal: it never reaches the written map, and
it is listed in the store's internal-metadata keys so it is never serialized
to the answer LLM. Labels come from a small, fixed set:

- `doi` -- a resolved DOI record (tier `doi-service`)
- `pdfmeta` -- the PDF Info dict (tier `pdf-info`)
- `pdftext` -- text/layout extraction, including the chunk-heading title
  fallback (`docling`, `layout-regex`, `regex`, `chunk-heading`)
- `unknown` -- no attributable source, e.g. the filename-stem title fallback

An unrecognised tier or label collapses to `unknown` instead of failing, so a
newly added tier can never break the block.

### Provenance is advisory

`_provenance` never gates a load, a store build or a lint. Reading it
(`klea_utils.biblio.provenance.get_field_provenance`) never raises: a missing,
malformed or non-dict block yields an empty mapping. `lint_file_provenance`
reports missing, empty or `unknown` provenance as advisory notes in a separate
`advisories` section of the report; those notes never join
`lint_file_metadata`'s issues, so a map written before this change lints
exactly as it did before.

### Labels come from the existing merge

Provenance adds no re-extraction, no new network call and no new precedence
rule: a field's label is the tier that already won that field during
gap-filling. Derived keys inherit the label of the field they were built from
(`url_doi` from `doi`, `url_<n>` from `urls`), so the inheritance is
deterministic and needs no tier of its own.

### Cache compatibility

The chunk cache pickles `(docs, extracted)`. Fresh entries carry
`_field_sources` and rebuild an identical `_provenance` block on a cache hit.
Older cache entries have no `_field_sources`: they degrade to `unknown` labels
(or an empty block for a `(docs, {})` payload) and never raise, so no cache
invalidation or re-conversion is required.

### Phase 2: BibTeX merge (`map-bib`)

A future `map-bib` command will merge a BibTeX file into an existing metadata
map under the constraints recorded here, so the merge and the provenance block
stay consistent:

- Matching ladder: try the citation key first, then the BibTeX `file` field
  basename, then the DOI; only after those fall back to fuzzy matching on
  title and authors.
- Ambiguity is never resolved by guessing: a fuzzy match that is not clearly
  better than the runner-up is skipped and reported.
- Writes are `DEFAULT`-only. Heading-keyed entries stay untouched, and a
  conflicting existing value is reported rather than silently overwritten.
- Merged fields get an `unknown` label unless the merge can name a source
  tier, keeping the advisory contract intact.

## Consequences

- Reviewers can see which tier produced a field and fix that tier instead of
  patching the map by hand.
- The metadata map grows by one small, versioned, non-authoritative block per
  file; existing maps stay valid and lint unchanged.
- The label set is deliberately coarse. Finer labels can be added by bumping
  `PROVENANCE_VERSION` without breaking existing readers.
- `map-bib` must extend `TIER_TO_LABEL` (or fall back to `unknown`) so imported
  fields stay inside the same contract.
