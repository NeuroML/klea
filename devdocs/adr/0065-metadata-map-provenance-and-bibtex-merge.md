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
  "fields": {"title": "docling", "year": "pdfmeta", "doi": "doi"}
}
```

`_field_sources` itself stays internal: it never reaches the written map, and
it is listed in the store's internal-metadata keys so it is never serialized
to the answer LLM. Labels come from a small, fixed set:

- `doi` -- a resolved DOI record (tier `doi-service`)
- `pdfmeta` -- the PDF Info dict (tier `pdf-info`)
- `docling` -- Docling's structured metadata (tier `docling`)
- `layout-regex` -- regex over the layout-region text (tier `layout-regex`)
- `regex` -- regex over the full document text (tier `regex`)
- `chunk-heading` -- the first chunk heading used as a title fallback
  (tier `chunk-heading`)
- `filename-stem` -- the filename stem used as a last-resort title
  (tier `filename-stem`)
- `bibtex` -- a field imported by `map-bib` (tier `bibtex`)
- `unknown` -- no attributable source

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

### Phase 2: BibTeX merge (`map-bib`) -- implemented

`klea-stores-create map-bib <file.bib> <source_dir>` merges a BibTeX file into
an existing metadata map under the constraints recorded here, so the merge and
the provenance block stay consistent:

- Matching ladder: the citation key first, then the BibTeX `file` field
  basename, then the normalised DOI; only after those fall back to fuzzy
  matching, which needs at least two of {title, first-author family name,
  year} to agree.
- Ambiguity is never resolved by guessing: a rule that yields more than one
  candidate, or a fuzzy match that is not clearly better than the runner-up,
  is skipped and reported.
- Writes are `DEFAULT`-only. Heading-keyed entries stay untouched. Gap fill is
  the default: a field is written only when it is absent or empty, and a
  conflicting existing value is reported rather than silently overwritten.
  `--overwrite` is the explicit opt-in that lets BibTeX win, still reporting
  every replaced value; `--dry-run` prints the same report without writing.
- Merged fields get a `bibtex` label: `bibtex` is added to `SOURCE_LABELS` and
  to `TIER_TO_LABEL` (so `label_for_tier("bibtex") == "bibtex"`) without
  bumping `PROVENANCE_VERSION`, since the block shape is unchanged. `_sources`
  and `_metadata_complete` are not recomputed -- a BibTeX import is advisory
  and must never silently mark a map complete -- and `_field_sources` is never
  written to the map.
- Parsing is delegated to `bibtexparser` 2.x (`>=2.1,<3`, declared in the
  `ingest` extra): maintaining a BibTeX parser is not our job, and a malformed
  entry is still collected in the report instead of aborting the whole import.

### Amendment: the parser is `bibtexparser`, not in-repo

This supersedes the earlier note that `biblio/bibtex.py` was a small in-repo
parser with no BibTeX library as a dependency. We now depend on
`bibtexparser` 2.x (`>=2.1,<3`, declared in the `ingest` extra) for parsing the
`.bib` file; the pin to major 2 keeps the 2.x API that module is written
against, so a 3.x cannot silently change the parse stack. What stays bespoke in
`biblio/bibtex.py`: attachment basename extraction (`_file_basenames`), DOI and
year normalisation, the `problems` report contract, and the
`FileNotFoundError` behaviour of `parse_bibtex_file`.

## Consequences

- Reviewers can see which tier produced a field and fix that tier instead of
  patching the map by hand.
- The metadata map grows by one small, versioned, non-authoritative block per
  file; existing maps stay valid and lint unchanged.
- The label set names the extraction process that produced each field
  (`doi`, `pdfmeta`, `docling`, `layout-regex`, `regex`, `chunk-heading`,
  `filename-stem`, `bibtex`), so a reviewer can see which stage won a field.
  The block shape is unchanged, so `PROVENANCE_VERSION` stays 1.
- `map-bib` must extend `TIER_TO_LABEL` (or fall back to `unknown`) so imported
  fields stay inside the same contract.

### Amendment: Phase 3, surfacing provenance coverage

The first Phase 3 increment is implemented. `klea-stores-create map-lint` now
renders an advisory `Provenance coverage:` summary -- how many source-file
entries carry a `_provenance` block, how many fields are `unknown` or
unlabelled, and an optional label distribution -- computed from a new
`provenance` report key in `format_metadata_lint_report`. The counts are taken
over source-file entries only, so heading-keyed map entries cannot inflate the
total, and the summary never affects the exit status.

Backfilling maps written before the block existed remains deferred (tracked in
`devdocs/backlog.md`); the finer per-process labels are now implemented.
