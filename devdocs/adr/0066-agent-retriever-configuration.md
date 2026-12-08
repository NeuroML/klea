---
status: "accepted"
date: 2026-12-08
decision-makers: Klea maintainers
consulted: Klea agent and retrieval maintainers
informed: Klea contributors
---

# Agent retriever configuration for scientific evidence retrieval

## Context and Problem Statement

ADR-0029 (`devdocs/adr/0029-agent-correctness-architecture.md`) deferred the
agent-side retrieval wiring: the scientific path needs a retriever to look up
evidence for a plan step, but the agent was left without a configuration
source for one.  That deferral stayed harmless while the scientific path was
only partly built.

ADR-0065
(`devdocs/adr/0065-scientific-evidence-and-claim-verification.md`) settled the
evidence-step contract: `Retrieving evidence` decides, in one place, whether
evidence is required, which catalogue domain the lookup is confined to, and
the query itself, and the verifier reads the resulting hits.  ADR-0065 fixes
what the node must do, but it does not say where the retriever configuration
that the node consumes comes from.

The concrete consequence is that operators could not enable scientific
evidence retrieval at all.  In `agent_pkg/klea_agent/klea_agent.py` the
`self.stores` collection is only built when `llm_models['embedding']` carries
a model name, so a deployment that did not declare an embedding model there
had no stores, no retriever configuration, and therefore `source_available`
stayed `False`.  The stale wording around that flag also implied the feature
was merely unimplemented rather than unconfigured.

This decision covers the agent's retriever-configuration source and the
embedding-role choice that the vector-domain path depends on.  It supersedes
the corresponding deferral in ADR-0029.

## Decision Drivers

* Operators must be able to enable scientific evidence retrieval without
  editing code, and to opt in per domain rather than globally.
* The agent configuration must stay the single, validated source of the
  retriever settings that the evidence step consumes.
* BM25-only deployments must work without forcing an embedding model on them.
* The chosen shape must mirror the retrieval package's own configuration so
  the two do not drift.
* The change must be reviewable and testable in isolation from the graph
  wiring that consumes it.

## Considered Options

* (a) Load the file named by `AppConfig.general.stores_config`, through
  `klea_utils.stores.utils.resolve_stores_config_path`, exactly as the store
  tools do.
* (b) Add a `domains` section to the agent `AppConfig` and build the
  `RetrieverConfig` from it, mirroring `rag_pkg/klea_rag/config.py`.
* (c) Leave `source_available` `False` and only remove the stale wording.
* Embedding-role variant: reuse the stores tool's own environment lookup, or
  introduce an agent model role for embedding.

## Decision Outcome

Chosen option: "(b) Add a `domains` section to the agent `AppConfig` and
build the `RetrieverConfig` from it", because it keeps the agent
configuration as the single validated source, mirrors the retrieval package
so the two cannot drift, and lets each domain opt in on its own.

The implementation introduces `PerDomainConfig(BasePerDomainConfig)` carrying
`mcp_servers` in addition to the base fields, and `AppConfig.domains`
defaults to an empty mapping so an unconfigured agent keeps the previous
behaviour.  `_configure_resources` builds `domain_stores` by serialising each
domain with `model_dump(include={description, vector_stores, bm25_stores,
filter_fields})`, then sets `self.retriever_config = RetrieverConfig(domains=...)`
or `None` when no domain is configured.  `source_available` becomes
`retriever_config is not None and (stores is not None or bm25_stores is not
None)`.

For the embedding role the agent model role is chosen over the stores tool's
ad hoc environment lookup: an `embedding` `LLMModel(required=False)` role is
added and filled from `KLEA_AGENT_EMBEDDING_MODEL`.  Marking it optional lets
a BM25-only deployment declare no embedding model and still retrieve.

### Consequences

* Good, because operators can enable evidence retrieval through configuration
  alone, per domain, with the settings validated together with the rest of
  the agent configuration.
* Good, because the embedding role is declared alongside the other model
  roles instead of being read from a separate environment lookup, so one
  mechanism governs model selection.
* Good, because BM25-only domains need no embedding model and still satisfy
  `source_available`.
* Good, because the deferral in ADR-0029 is lifted rather than left standing
  as contradictory text.
* Bad, because an operator who wants vector-domain retrieval must now
  configure both the domains and an embedding model before evidence
  retrieval works at all.
* Bad, because the agent carries a second, agent-owned view of the store
  settings that the store tools read from `stores_config`, so an operator who
  edits only one of the two sees the other lag behind.

### Confirmation

Configuration tests build an `AppConfig` with and without a `domains` section
and assert that `retriever_config` is set or `None` accordingly, that the
serialised domain carries only `description`, `vector_stores`, `bm25_stores`
and `filter_fields`, and that `source_available` follows the stores and BM25
predicate.  The evidence-step tests cover a BM25-only domain running without
an embedding model.  The deferral claim in ADR-0029 is checked by reading the
ADR rather than by a test.

## Pros and Cons of the Options

### (a) Load the file named by `AppConfig.general.stores_config`

Read the same store configuration file the store tools resolve through
`klea_utils.stores.utils.resolve_stores_config_path`.

* Good, because a single file then drives both the store tools and the
  evidence step.
* Neutral, because the resolution helper already exists and needs no new
  code.
* Bad, because the file format is the retrieval package's, not the agent's,
  so an agent setting cannot be expressed without touching that format.
* Bad, because file-based settings escape the agent configuration's
  validation and defaults.

### (b) Add a `domains` section to the agent `AppConfig`

Declare the domains in the agent configuration and build `RetrieverConfig`
from them, mirroring `rag_pkg/klea_rag/config.py`.

* Good, because it keeps one validated configuration source and lets each
  domain opt in individually.
* Good, because it mirrors the retrieval package's shape and so resists
  drift.
* Neutral, because it introduces an agent-owned view of settings the store
  tools read elsewhere.
* Bad, because it adds a second place where store settings can be edited.

### (c) Leave `source_available` `False` and drop the stale wording

* Good, because it is the smallest change and touches no runtime code.
* Bad, because operators still cannot enable evidence retrieval.
* Bad, because it leaves ADR-0029's deferral open while removing only the
  text that described it.

### Embedding-role variant: reuse the stores tool's environment lookup

* Good, because the lookup already exists and the stores path already relies
  on it.
* Bad, because it creates a second, unvalidated way to select a model,
  separate from the declared model roles.

### Embedding-role variant: an agent model role (chosen)

* Good, because the embedding model is declared with the other roles and
  inherits their validation and defaults.
* Good, because marking the role optional keeps BM25-only deployments working.
* Bad, because an operator must set the new environment variable rather than
  relying on the lookup they already use for the store tools.

## More Information

This decision implements the retrieval input that ADR-0065
(`devdocs/adr/0065-scientific-evidence-and-claim-verification.md`) requires
of the `Retrieving evidence` step and lifts the agent retrieval deferral
recorded in ADR-0029
(`devdocs/adr/0029-agent-correctness-architecture.md`).  The configuration
shape follows `rag_pkg/klea_rag/config.py`, and the store resolution helper
that option (a) would have used is
`klea_utils/stores/utils.py` (`resolve_stores_config_path`).
