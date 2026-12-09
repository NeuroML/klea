# Store creation pipeline: chunk, store, and build

Status: architecture note.  Reflects the post-chunk-worker state
(`StoresBuilder.chunk_all` always worker-isolated, `build` composes
chunk + streaming store).

## Overview

`klea-stores-create` turns a directory of source documents (PDF, Markdown,
etc.) into a vector store and a BM25 keyword store.  Three commands share
one cache (`<source>/.klea-cache/`):

* `chunk` -- convert + chunk + cache + write `metadata-map.template.json`
* `store` -- load cached chunks, fold a metadata map, embed, write to stores
* `build` -- one-shot `chunk` (cache-only) + `store` (streaming)

Large corpora (thousands of PDFs) must stay memory-bounded.  Docling leaks
memory per conversion that cannot be freed in-process
(docling-project/docling#2788), so `chunk` (and `build`'s chunk phase)
isolates conversion in short-lived subprocess workers.  `store` (and
`build`'s store phase) streams cached chunks one file at a time.

```
Source directory  ─┐
                   │
            .klea-cache/  ◄─── shared by all three commands
            ├── *.pkl              per-file chunk cache (atomic write)
            ├── *.pkl.corrupt      moved-aside unreadable entries
            ├── doi-cache.json     DOI resolution cache (atomic + batched)
            ├── metadata-map.template.json
            └── <collection>.manifest.json
```

## Flowchart

```mermaid
flowchart TD
    subgraph CLI["klea-stores-create CLI (ui/stores_create.py)"]
        CHUNK["chunk --worker-mem-limit 4GiB --worker-batch-size 200"]
        STORE["store --collection NAME --store URI [--metadata-map PATH]"]
        BUILD["build --worker-mem-limit --worker-batch-size (same as chunk)"]
    end

    subgraph CHUNK_ALL["StoresBuilder.chunk_all (ingestion.py)"]
        FIND["_find_files(source_dir)"]
        HASH["_hash_file per file → current_hashes"]
        CACHE_CHECK{"_load_from_cache hit?"}
        LOAD_CACHED["In-parent: _load_from_cache\n+ _extract_metadata_fallback if needed\n+ _build_file_headings_entry"]
        PENDING["pending = uncached files"]
        DISPATCH["Parent: dispatch_conversion_batches\n(one fresh spawn worker per batch)"]
        WRITE_HEADINGS["_build_file_headings_entry per file"]
        PRUNE["_prune_cache(current_hashes)\n+ .corrupt artifacts"]
    end

    subgraph WORKER["Conversion worker (stores/chunk_worker.py) — one process per batch"]
        direction TB
        WCFG["ChunkWorkerConfig\n(source_path, max_tokens, tokenizer_model,\ndo_ocr, mem_limit_bytes, log_level)"]
        WLOOP["For each file in batch:\n - update shared current_file Value\n - _over_mem_limit? → defer tail\n - _convert_and_chunk (Docling)\n - _save_to_cache (atomic)\n - _build_file_headings_entry\n - queue.put(ChunkItemResult)"]
        WSENTINEL["queue.put(None) sentinel"]
        WFLUSH["resolver.close() flushes DOI cache"]
    end

    subgraph PARENT_SUPERVISION["Parent supervision (chunk_worker._run_one_worker)"]
        SPAWN["spawn get_context(spawn).Process\ntarget=_run_worker_and_put"]
        QPOLL["Poll queue.get(timeout=1)\ncollect incremental results"]
        EXITC{"process.is_alive()?"}
        LOGDEATH["log pid/exitcode/signal + current_file\ncollected N/M"]
        KILL["kill on timeout / hang"]
    end

    subgraph STORE_PATH["Store path (ingestion.py)"]
        RESOLVE_MAP["_resolve_metadata_map or _load_metadata_map(template)"]
        LOAD_FOLD["_load_and_fold_results(source_path, map, strict)\n— generator, yields per file"]
        FOLD["_fold_metadata_map per chunk"]
        STORE_ALL["store_all(results: Iterable)\n- total = _find_files(source_dir)\n- per file: manifest skip, sanitize, embed in batches\n- BM25 inline: pickle.dump per embed_batch_size"]
        WRITE_BM25["write_bm25_store (standalone, same batching)"]
        MANIFEST["_save_manifest"]
    end

    subgraph BM25_READERS["BM25 corpus readers (EOF-loop)"]
        BM_R["retrieval/bm25.py _instantiate_store"]
        SL_AUTO["ui/stores_create store auto-lint"]
        SL_CMD["ui/stores_create store-lint"]
    end

    CHUNK --> FIND --> HASH --> CACHE_CHECK
    CACHE_CHECK -- hit --> LOAD_CACHED --> WRITE_HEADINGS
    CACHE_CHECK -- miss --> PENDING
    WRITE_HEADINGS --> PENDING_CHECK{"pending?"}
    PENDING --> DISPATCH
    PENDING_CHECK -- "no" --> PRUNE
    PENDING_CHECK -- "yes" --> DISPATCH
    DISPATCH --> SPAWN --> WLOOP --> WSENTINEL --> WFLUSH
    WLOOP -. current_file Value .-> QPOLL
    QPOLL --> EXITC
    EXITC -- "died mid-batch" --> LOGDEATH --> DISPATCH
    EXITC -- "sentinel / timeout" --> QPOLL
    QPOLL -- "batch done" --> PRUNE
    PRUNE --> CHUNK_DONE["return file_headings\nwrite_heading_template"]

    BUILD --> CHUNK
    CHUNK_DONE -. "build only" .-> RESOLVE_MAP
    STORE --> RESOLVE_MAP
    RESOLVE_MAP --> LOAD_FOLD --> STORE_ALL --> MANIFEST
    STORE_ALL -. "bm25_path set" .-> BM_R
    WRITE_BM25 -. "standalone" .-> BM_R
    BM_R & SL_AUTO & SL_CMD --> BM25_READERS
```

## Chunk in detail

1. **Find + hash** — `_find_files` lists ingestible files (skips `.klea-cache/`,
   the store dir, the metadata-map file).  Each file is hashed with
   `xxhash` for the cache key; every hash goes into `current_hashes`
   (whether conversion succeeds or not) so `_prune_cache` can mirror the
   source directory.

2. **Phase A — cache hits in the parent** — the parent stays lean (it
   never loads Docling's models).  For each file whose `.pkl` exists:
   `pickle.load` is guarded — `EOFError`/`UnpicklingError`/etc. moves the
   file aside as `*.pkl.corrupt` and the file becomes uncached.  A legacy
   entry with no persisted extraction runs the text-only fallback
   (`_extract_metadata_fallback`).  `_build_file_headings_entry` builds
   `{"DEFAULT": {extracted}, "heading > heading": {}}`, adding the
   advisory `_provenance` block to the DEFAULT entry (see "Metadata map
   shape and provenance" below).

3. **Phase B — conversion workers** — `pending` uncached files are
   handed to `dispatch_conversion_batches` (`chunk_worker.py`).  One fresh
   `spawn` worker per `worker_batch_size` (default 200) files.  The parent
   logs `Processing files X-Y/N (batch #K)`.

   Each worker (`convert_batch_worker`):
   * rebuilds its own `StoresBuilder` + calls `_ensure_tokenizer` + makes
     its own `DoiResolver` (fresh HTTP client, loads `doi-cache.json` at
     start)
   * before each file checks `_current_rss_bytes` (`/proc/self/status`
     VmRSS) against `mem_limit_bytes` (`--worker-mem-limit` GiB, default
     4 — includes the ~1-1.5 GiB models).  Over the cap → remaining files
     returned as `deferred` for a fresh worker.  On non-Linux the check
     is `None` and only `batch_size` bounds the worker.
   * updates a shared `current_file` `Value` so the parent can name the
     file being processed when the worker dies
   * `queue.put` per-file `ChunkItemResult` (`ok`/`zero_chunks`/`failed`)
     and a final `None` sentinel; `resolver.close()` flushes batched DOI
     saves.

4. **Parent supervision** — `_run_one_worker` polls `queue.get(timeout=1)`,
   collecting incrementally and logging `Completed {file} (N/M in batch)`.
   On `Empty` + `not is_alive()` it logs `pid`/`exitcode`/`signal`,
   the file from `current_file` and `collected N/M`; deferred tails are
   prepended to `pending` for a fresh worker.  Hung workers are `kill()`ed
   after `4h`.

5. **Prune + return** — `_prune_cache` removes stale `*.pkl` and healed
   `*.pkl.corrupt` artifacts; `file_headings` is returned (only headings —
   chunks live on disk, read back by `store`).

`--worker-mem-limit` and `--worker-batch-size` — a worker stops at
whichever comes first.  Fully-cached re-runs have empty `pending` and spawn
zero workers.

## Metadata map shape and provenance

A per-file map entry is `{"DEFAULT": {...}, "heading > heading": {}, ...}`:
the `DEFAULT` dict holds the extracted bibliographic fields every chunk
inherits, and one empty placeholder per unique heading chain lists the
sections for the researcher to fill in.  `store` folds the DEFAULT fields
into each chunk (`_fold_metadata_map`).

The DEFAULT entry also carries a versioned, advisory `_provenance` block
(ADR-0065):

```json
"_provenance": {"version": 1, "fields": {"title": "docling", "year": "pdfmeta"}}
```

Each field maps to the per-process label of the extraction tier that won it during the
gap-fill merge in `biblio/extract.py`:

* `doi` -- a resolved DOI record (`doi-service`)
* `pdfmeta` -- the PDF Info dict (`pdf-info`)
* `docling` -- Docling's structured metadata (`docling`)
* `layout-regex` -- regex over the layout-region text (`layout-regex`)
* `regex` -- regex over the full document text (`regex`)
* `chunk-heading` -- the first chunk heading, used as a title fallback
  (`chunk-heading`)
* `filename-stem` -- the filename stem, used as a last-resort title
  (`filename-stem`)
* `bibtex` -- a field imported by `map-bib` (`bibtex`)
* `unknown` -- no attributable source

Derived keys inherit their source (`url_doi` from `doi`, `url_<n>` from
`urls`), and an unrecognised tier or label collapses to `unknown` instead of
failing.  The raw `_field_sources` map is internal: it is collapsed into
`_provenance` and dropped when the entry is built, and it is in the store's
internal-metadata keys, so the answer LLM never sees it.  Provenance is
advisory only: `get_field_provenance` never raises, and `map-lint` reports
missing, empty or unknown provenance as advisories, never as issues, so a map
written before the block existed lints exactly as before.  `map-lint` also
prints an aggregate `Provenance coverage:` summary over source-file entries
(see the linters note below).

### Importing a BibTeX file (`map-bib`)

`klea-stores-create map-bib <file.bib> <source_dir>` merges the entries of a
BibTeX file into an existing metadata map (Phase 2 of ADR-0065).  The map is
resolved exactly as `map-lint` resolves it: `--metadata-map`/`-M` when given,
otherwise `metadata-map.template.json` in the source directory's cache folder.

Each record is placed with the documented matching ladder, tried in order:

1. `citation_key` -- the record's citation key against a map key or that key's
   stem (casefolded, punctuation-insensitive).
2. `file` -- a BibTeX `file` attachment basename against a map key.
3. `doi` -- the normalised DOI (URL/`doi:` wrapper stripped, casefolded)
   against the entry's `doi`/`url_doi`.
4. `fuzzy` -- at least two of {normalised title, first-author family name,
   year} agree.

The first rule that yields a candidate decides the outcome, and an exact rule
with more than one candidate is `ambiguous`.  Ambiguity is never resolved by
guessing: an ambiguous or unmatched record is skipped and reported.

Writes are `DEFAULT`-only -- heading-keyed entries are never touched.  The
default is gap fill: a field is written only when it is absent or empty in
`DEFAULT`, while a differing existing value is kept and listed as a conflict.
`--overwrite` flips this to BibTeX-wins for the matched entry, still reporting
every replaced value.  `--dry-run` computes and prints the same report without
writing the map, and `--report <path>` also saves the rendered report.

The report has a matched, an ambiguous, an unmatched, a conflicts and a
malformed section plus a one-line summary; skips are reported, not failures,
and the command exits non-zero only when it could not place any record it read.
Every field the merge writes gets the `bibtex` provenance label (see above), so
a reviewer can tell an imported value from an extracted one; `_sources` and
`_metadata_complete` are deliberately not recomputed, because a BibTeX import
is advisory and must not silently mark a map complete.

The `.bib` file is parsed with `bibtexparser` 2.x (`>=2.1,<3`, declared in the
`ingest` extra) rather than a hand-written reader. What stays ours in
`biblio/bibtex.py`: attachment basename extraction (`_file_basenames`), DOI and
year normalisation, the `problems` report contract and the `FileNotFoundError`
behaviour of `parse_bibtex_file`, so a malformed entry is still collected in the
report rather than aborting the import.

## Store in detail

`store` is cache-only: every source file must have a `.pkl`.

* `_load_and_fold_results(..., strict=True)` (default) is a **generator**
  — it yields `(file_hash, docs, file_path)` per file, folding the map
  via `_fold_metadata_map` (and warning when no chunk resolves metadata).
  `strict=True` raises on a file with no cache entry; `build` passes
  `strict=False` to skip files whose conversion failed so the rest is
  stored.
* `store_all(results: Iterable, ..., bm25_path)` derives `total` from
  `_find_files(source_dir)` (generators have no `len`) and iterates once.
  Incremental manifest: unchanged files skipped, changed files' old IDs
  deleted, new files added.  Sanitised copies are embedded in
  `embed_batch_size` chunks; empty-list metadata dropped only on the copies.
* **BM25** — when `bm25_path` is set, `store_all` writes inline: one
  `pickle.dump(batch)` per `embed_batch_size` chunks, so the corpus
  never holds more than a batch in memory.  The standalone
  `write_bm25_store` helper does the same.  Readers loop `pickle.load`
  until `EOFError` — batched corpora and legacy single-list corpora are
  both loadable (`retrieval/bm25.py:101`, `ui/stores_create.py:473`,
  `ui/stores_create.py:558`).

## Build

`build` (`ingestion.py:163`, CLI `ui/stores_create.py:619`) composes the
two bounded paths:

1. `chunk_all` in worker-isolated, cache-only mode (no map, no collected
   results) → `file_headings`.
2. `write_heading_template` (or resolve the explicit map) → `metadata_map`.
3. `_load_and_fold_results(source_path, map, strict=False)` → `store_all`.

No phase holds the whole corpus; `build --worker-mem-limit`/`--worker-batch-size`
are the same flags as `chunk`.

## Caches

* **`.klea-cache/*.pkl`** — `(docs, extracted)` tuples.  `_save_to_cache`
  writes atomically (`NamedTemporaryFile` + `os.replace`); stray `.tmp`
  cleaned in `finally`.  Unreadable entries are quarantined as
  `*.pkl.corrupt` (preserving bytes) and pruned with orphaned entries by
  `_prune_cache(current_hashes)` at the end of every `chunk_all` call,
  making ingest resumable and self-healing after OOM-kills or `Ctrl-C`.
  See ADR-0001 for worker isolation; the cache hygiene is the
  resumable complement.  `extracted` also carries the internal
  `_field_sources` map, so a cache hit rebuilds an identical `_provenance`
  block; legacy caches without it read as `unknown` labels (or an empty
  block) and are never treated as corrupt.
* **`doi-cache.json`** — `{doi: BiblioRecord}` dict, loaded at resolver
  init.  Writes are atomic (same temp+replace) and batched: at most once
  per 25 new resolutions, plus a flush on `close()`.  Workers each load
  the current file at start and flush on exit; phases are sequential so
  appends are preserved.  Human-readable; tolerates loss (`{}` on corrupt).

## Operational notes (demoted from ADRs)

The following are features that do not warrant separate ADRs but are
part of the ingest contract; they live here to keep ADR count focused
on structural decisions.

* **OCR-aware pre-check (was 0023).** `klea-stores-create pre-check
  <source>` classifies PDFs by whether they have a text layer (via
  `pypdfium2` char count) rather than by publication year, reporting
  `needs OCR` vs `text-based`.  With `--organise` it copies files
  into `ocr/` and `no-ocr/` subdirectories (source dir untouched)
  and prints a two-pass `chunk` workflow.  The worker respects the
  per-file `do_ocr` flag (`ChunkWorkerConfig.do_ocr`) and the
  `DOCLING_DEVICE=cpu` / `DOCLING_NUM_THREADS` env tuning for
  CUDA < 7.0 GPUs.  Before spawning workers, `chunk_all` runs a tiny
  CUDA op in a subprocess (`stores/gpu_check.py`) and stops with that
  hint if it fails, instead of every file failing (issue 123).

* **Store/map linters (was 0024).** `klea-stores-create store-lint
  <corpus.pkl>` runs LLM-free, deterministic checks over a written
  BM25 corpus (summary, near-empty text from conversion/OCR miss,
  missing bibliographic metadata, `file_name` structural checks) and
  prints evenly-spaced contiguous sample windows.  It is also printed
  automatically when a BM25 corpus is written.  `klea-stores-create
  map-lint <dir>` runs the same style checks over the metadata map
  (missing `DEFAULT`, suspicious titles/DOIs, year/filename
  mismatches, `venue` staleness, excess `url*` keys, heading-keyed
  vs filename-keyed map detection) and exits non-zero for fatal
  conditions.  Both are source-document-aware.  Provenance notes
  (missing, empty or unknown `_provenance`) are printed in a separate
  advisories section, alongside an aggregate `Provenance coverage:`
  line that names how many source-file entries carry a `_provenance`
  block, how many fields are `unknown` or unlabelled, and the label
  distribution.  Heading-keyed map entries are excluded from that file
  count, and none of these notes affect the exit status.

* **Char-budgeted reference material (was 0027).** `max_refs_size`
  (default 20000 chars in `GeneralConfig`) caps the *serialized* reference
  material fed to the answer LLM, not the number of retrieved docs.
  `RetrieveInfoNode` first fetches per-store `k`/`k_max`/`k_inc`
  candidates (RRF-merged per ADR-0012), then
  `truncate_reference_material` applies the single global char budget
  in RRF order.  This separates *fetch depth* (`k`) from *LLM context*
  cost.

* **Robust structured-output enforcement (was 0031).** The node
  template (ADR-0019) enforces `output_schema` both in the LangChain
  `invoke` call *and* as an injected schema block in the system
  prompt (recency: schema last, closest to the human query) so models
  that ignore `invoke`-time schemas still conform.  See
  `docs/concepts/mcp.rst` docstring-first convention and
  `klea_utils/nodes/base.py:722` for the prompt placement; the
  `griffe` `Args:` parsing → tool schema remains the single source.

## References

* `utils_pkg/klea_utils/stores/ingestion.py` — `StoresBuilder`
* `utils_pkg/klea_utils/stores/chunk_worker.py` — workers
* `utils_pkg/klea_utils/biblio/doi.py` — `DoiResolver`
* `utils_pkg/klea_utils/ui/stores_create.py` — `chunk`/`store`/`build`/`map-bib`
* `utils_pkg/klea_utils/biblio/extract.py` -- extraction cascade (tier merge)
* `utils_pkg/klea_utils/biblio/provenance.py` -- the `_provenance` block
* `utils_pkg/klea_utils/biblio/bibtex.py` -- tolerant BibTeX parser
* `utils_pkg/klea_utils/biblio/bib_match.py` -- BibTeX -> map matching ladder
* `utils_pkg/klea_utils/biblio/bib_merge.py` -- BibTeX merge, conflicts, report
* `utils_pkg/klea_utils/stores/map_lint.py` -- map-lint, incl. provenance advisories
* ADR: `../adr/chunk-workers.md`, `../adr/0065-metadata-map-provenance-and-bibtex-merge.md`
