---
status: "accepted"
date: 2026-11-14
decision-makers: Klea maintainers
consulted: none
informed: none
---

# Skills: dual invocation (Planner tool call plus explicit /skill) with a precedence-ordered discovery path

## Context and Problem Statement

`/skills` is recorded as deferred in `backlog.md` (lines 406-440): skills are not designed, so the command surface is undefined, and the backlog sketched a user-invoked, user-scoped artifact loaded into `Discovery` next to the `AGENTS.md`/`CLAUDE.md` item. No skill loading exists anywhere in the tree, so this first design fixes the shape every later slice builds on.

Two questions drive the decision. First, who activates a skill: the user (an explicit `/skills` command, the backlog's assumption), the model (a tool call chosen by the Planner, as the surrounding harness ecosystem does), or both. Second, where skills come from: the backlog leaned to user-level artifacts under a still-unsettled standard path, while the Agent Skills specification now defines a project-level scope (`.agents/skills` in the project) as well as a user-level one, and open proposal agentskills/agentskills#656 adds package-scoped system paths with a lazy discovery flow.

The scope of this decision is the loading contract: the search-path set and its precedence, the format accepted, how skill metadata is disclosed to the Planner, how an activated body becomes session state, how the explicit command is shaped, how permissions and access levels apply, and the bounds. It does not decide the body of any individual skill.

## Decision Drivers

* Ecosystem parity: a skill only the user can load cannot serve the model's own task decomposition, which is how the surrounding harnesses use skills.
* Prompt-cache stability (ADR-0028): the catalog and the loaded bodies must not churn the stable system prefix.
* Least privilege (ADR-0037): activation reads files and injects content into prompts, so it must respect the tool access level and the path gate.
* Reuse of existing session state: `Discovery`/`DiscoveryItem` already exist and are rendered into the Planner and answer prompts, so a loaded body needs no new state field.
* No new command framework: ADR-0047 already provides the session-command surface (`system/session-commands.md`).
* Session scoping: a loaded skill must survive a working-directory change and a normal turn reset, like the instruction file item.

## Considered Options

* (A) User-only `/skills`: the backlog's status quo; only an explicit command loads a skill.
* (B) Model-only activation: a tool the Planner may call; no user-facing command.
* (C) Both paths over one shared lazy body loader (chosen).
* Sub-decision 1: a dedicated activation tool versus letting the model read `SKILL.md` with the ordinary file tools.
* Sub-decision 2: the body held as session state versus re-read on each turn.
* Sub-decision 3: an always-on catalog versus a catalog disclosed only when relevant.

## Decision Outcome

Chosen option: "(C) Both paths over one shared lazy body loader", because parity and user control are not in tension here: both paths funnel into the same read-and-parse step, so the second path costs one registry entry and no new mechanism, while either path alone leaves a real gap (user-only cannot serve model-driven tasks; model-only removes the deliberate, inspectable surface the backlog asked for).

### Two loading paths, one body loader

* Model path. The Planner sees the skill catalog (name and description only) and activates one by calling a dedicated activation tool with the skill name. The step is a normal plan step, so it inherits plan validation, the binder's `suggested_tools` narrowing, dispatch, and the `inspect` provenance trail.
* User path. `/skills` is a session command in the ADR-0047 contract: `klass: session-state`, `persists: checkpoint`, `while_streaming: block`, with subcommands `list`, `load <name>`, `unload <name>` and `clear`. A bare `/skills` lists.
* Shared loader. Both paths call one function that resolves the name against the search paths, reads and validates the frontmatter, bounds the body, and returns a skill-tagged `DiscoveryItem`. Only the provenance differs (a plan step versus a command), which the stream events already distinguish.

Sub-decisions:

* A dedicated activation tool is chosen over plain file reads. A file read would need the model to know the absolute path, would bypass name resolution and precedence, and would produce an untagged item that the instruction-file drop set could mistake for project context. The tool carries the name-to-path resolution, and it is where the (deferred) trust check will land.
* The body is held as session state, not re-read per turn, because the body is the loaded instruction and re-reading would change it under a running plan; re-reading also costs a file read per turn and breaks the cache (ADR-0028).
* The catalog is always on when at least one skill exists, because the model cannot ask for a catalog it does not know exists; the sub-decision that matters is its size, which the metadata tier bounds (see Caps).

### Skill format

Adopted from the Agent Skills specification (https://agentskills.io/specification.md):

* A skill is a directory containing a `SKILL.md` file, optionally alongside `scripts/`, `references/` and `assets/` subdirectories; other files and directories are allowed.
* `SKILL.md` is YAML frontmatter followed by a Markdown body.
* `name` (required): at most 64 characters, lowercase letters, digits and hyphens only, no leading or trailing hyphen, no consecutive hyphens, and it must equal the parent directory name.
* `description` (required): at most 1024 characters, non-empty, stating what the skill does and when to use it.
* Optional: `license`, `compatibility` (at most 500 characters), `metadata` (a string-to-string map), and the experimental `allowed-tools` (a space-separated pre-approved tool list).
* Body: no format restriction; the specification recommends keeping the main file under 500 lines and around 5000 tokens, moving detail into `references/`.
* Progressive disclosure: metadata (roughly 100 tokens per skill) at startup, the body on activation, referenced resources only when a task needs them.
* Validation follows the specification's reference library (`skills-ref validate`); a skill whose frontmatter fails validation is reported and not loaded.

Klea adds one requirement the specification does not make: the frontmatter is parsed and validated before any body is read, so an invalid skill never enters a prompt.

### Discovery paths and precedence

Searched in this order; the first match for a name wins, and the source is recorded so provenance is visible in the `inspect` event and in `/skills list`.

1. `.agents/skills` under the session project root (`BaseGraphSchema.project_root`, ADR-0053), falling back to the run's client cwd for a loopback frontend (ADR-0055), then to the server's working directory. Project scope.
2. `AGENT_SKILLS_PATH`, a colon-separated list of base directories searched as `<entry>/<package>/` (agentskills/agentskills#656).
3. `$XDG_DATA_HOME/agents/skills/<package>/`, falling back to `~/.local/share/agents/skills/<package>/`. User scope.
4. `$XDG_DATA_DIRS/agents/skills/<package>/`, falling back to `/usr/local/share/agents/skills/<package>/` and `/usr/share/agents/skills/<package>/`. System scope, vendor-bundled packages.

The convention is project overrides user overrides system: a project skill whose name shadows a user or system skill wins, and the shadowed entries are reported by `/skills list` rather than silently hidden. This reverses the backlog's assumption that skills are "task-scoped, user-level artifacts, not project-specific" (`backlog.md` lines 421-429): project scope is added as the highest-precedence scope, not as a replacement, and the user-level scope the backlog described remains.

Trust gating. **Deferred -- not implemented in this pass.** The project scope is trusted as ordinary project content, like `AGENTS.md`. System and package scopes are not: a rogue package can drop files under a trusted package's name (agentskills/agentskills#656, section 4). For those scopes activation is planned to be read-only inspection first (list the skill's files, report bundled scripts and binaries versus static Markdown), then an explicit user confirmation, with the trust session-scoped unless persisted; until that flow lands every scope is used as-is. Vendors are encouraged to bundle static documentation only and to rely on host binaries in standard locations.

Deferred from issue 656: package-scoped lazy discovery as a distinct flow (the paths and the `AGENT_SKILLS_PATH` override are adopted, the trigger is not), directory-defined namespacing (`<package>.<subcomponent>:<skill>`), and the `discover_package_skills` meta-skill. Issue 656 is an open proposal, so none of these is fixed enough to build against; the search-path set is adopted because it degrades gracefully if the proposal changes.

### Catalog disclosure

The Planner receives a catalog built from the name and description of every discovered skill, one entry per skill, plus a one-line note that a skill can be activated by tool call or by `/skills load`. It follows the prompt conventions of `system/prompt-conventions.md`: the catalog is a conditional block composed with the base node's optional-section helper, omitted entirely (heading included) when no skill is discovered, so an installation without skills pays no tokens. It lives in the user prompt, not the stable system prefix, so discovery changes do not invalidate the cache (ADR-0028).

The answer composer sees the loaded bodies through the existing `discovery` variable (the same `Discovery.render()` path as `AGENTS.md`), not the catalog.

### Body as session state

An activated body becomes one `DiscoveryItem` whose `source` is the skill name and whose `content` is the body, held in `discovery_persistent` (the session-scoped `Discovery`, rendered into the Planner prompt in `agent_pkg/klea_agent/nodes/planner.py` and into the answer prompt in `agent_pkg/klea_agent/nodes/answer_from_results.py`). Skill-sourced items are tagged as such so that:

* the instruction-file refresh (`refresh_project_files` and the drop set limited to `PROJECT_INSTRUCTION_FILES`) never evicts a skill, matching the backlog's requirement (`backlog.md` lines 418-420);
* `/cwd` reconciles only the root instruction item and leaves loaded skills in place (the same requirement, lines 430-432), which the existing `/cwd` handler already does when the drop set is limited to the instruction files (`agent_pkg/klea_agent/commands.py`, the `/cwd` handler);
* `/skills unload` and `/skills clear` can remove exactly the skill-sourced items.

No new state field is added: `discovery_persistent` is already preserved across turns by the init graph (`agent_pkg/klea_agent/nodes/init_graph.py`), so a loaded skill survives a normal turn without new plumbing.

### The /skills command contract

Under ADR-0047 and the catalogue contract in `system/session-commands.md`:

* name `/skills`, `klass: session-state`, `side: server`, `persists: checkpoint`, `while_streaming: block`;
* subcommands `list` (the default, bare-command behaviour), `load <name>`, `unload <name>`, `clear`, each with its own argument hint;
* the handler mutates `discovery_persistent` and reports the outcome as a `message_for_user`, with an `inspect` event for provenance; it does not call a model;
* `load` of an unknown name lists the close matches; `unload` of a name that is not loaded is reported, not an error;
* a deployment can disable the command through `general.commands.disabled`, like any other (ADR-0047).

### Permission and access-level gating

* Activation is a tool call, so it is classified under ADR-0037 from its annotations: `read_only` and not destructive, so it is available in both `read_only` and `full`; a server that does not annotate fails closed, and an operator can pin the classification with `general.tool_access`.
* Disclosure and dispatch both apply the access filter (`filter_tools_info`, `check_server_enabled`), as described in `system/mcp-permissions.md` (lines 261-287).
* **Deferred -- not implemented in this pass.** The skill directory is a path the call touches, so the pre-dispatch path gate is meant to apply: a skill under a package path outside the project root would produce a path request like any other read, and an unapproved path would yield the synthetic error result. Dispatch does not currently raise that path request for a skill path.
* `/skills` itself is user-invoked and not model-gated; its own file reads go through the same boundary helpers, and `load` from an untrusted system scope is intended to require the trust confirmation described above (also deferred; see the trust-gating note).

### Caps

* Concurrent loaded skills: a small fixed cap, since every resident body enters the Planner and answer prompts and `Discovery` has no size budget of its own. The cap is configuration, not a constant in code.
* Per-body bound: a loaded body is truncated at a configured character budget with an explicit omission marker, so a pathological `SKILL.md` cannot flood the prompt. The truncation is reported to the user.
* Catalog bound: name plus description per skill, with the description capped at the specification's 1024 characters; a very large installation is bounded by the number of skills rather than by body size.
* The missing `Discovery` size budget is recorded as a follow-up: today the instruction file, artefacts and skills share one unbounded render, so the caps above are the interim guard.

### Consequences

* Good, because both the user and the model can load a skill, and both share one loader, one set of bounds and one provenance trail.
* Good, because the loaded body reuses `discovery_persistent`, so it survives a turn reset and a `/cwd` change with no new state.
* Good, because the catalog is omitted when empty and lives in the user prompt, so installations without skills pay nothing and discovery changes do not break the cache.
* Bad, because an always-on catalog spends prompt tokens proportional to the installed skill count, on every Planner call, even when no skill is relevant.
* Bad, because the trust confirmation will add friction to every system- or package-scope load until it is persisted, once that (currently deferred) flow lands.
* Bad, because project-over-user precedence contradicts the backlog's user-level framing and needs the backlog note amended.
* Neutral, because the specification is young and the search-path set may move; the precedence list is deliberately data-driven (a configured list) rather than hard-coded per path.

### Confirmation

* Prompt-render tests: the Planner prompt omits the catalog heading when no skill is discovered and contains each name and description when skills exist (the pattern of `agent_pkg/tests/test_planner.py`, `test_discovery_is_rendered`).
* A `/cwd` test asserting that a loaded skill item survives while the instruction item is reconciled (the pattern of `agent_pkg/tests/test_commands.py:451-462`).
* A discovery test that `refresh_project_files` never drops a skill-sourced item (the pattern of `agent_pkg/tests/test_discovery.py`).
* An access-level test that activation is refused at dispatch when the tool is filtered out, and that an unapproved path produces the synthetic error.
* A frontmatter-validation test for each rejection rule (missing `name`, name/directory mismatch, over-long description).
* A design review against this ADR before the command is published in `GET /commands`.

## Pros and Cons of the Options

### (A) User-only /skills

The backlog's assumption: a user-invoked command loads a skill body into `Discovery`.

* Good, because it is the smallest surface: no new tool, no catalog, no disclosure question.
* Good, because every load is deliberate and inspectable.
* Bad, because the model cannot use a skill for its own task decomposition, which is the main reason skills exist in the surrounding harnesses.
* Bad, because a user must know the skill exists and type its name, so discoverability is poor.

### (B) Model-only activation

A tool the Planner may call; no user-facing command.

* Good, because it needs no command surface and fits the existing tool pipeline exactly.
* Good, because the model can chain a skill into a plan.
* Bad, because it removes the explicit, auditable user action the backlog asked for, and a trust prompt on a model-chosen load is hard to place in the flow.
* Bad, because a user cannot load a skill the model does not think of, nor inspect what is loaded except through the inspection pane.

### (C) Both paths over one shared lazy body loader (chosen)

* Good, because the second path costs one registry entry: the loader, the bounds, the trust check and the provenance are shared.
* Good, because each path covers the other's blind spot (model-driven chaining versus explicit user control).
* Neutral, because two entry points must be kept consistent in their reporting; the shared loader and the shared `DiscoveryItem` shape contain that risk.
* Bad, because the catalog is always on for the model path, which costs tokens an installation may not want to spend.

## More Information

Amends the `/skills` notes in `backlog.md` (lines 406-440), in particular the user-level-only scoping at lines 421-429. Relates to ADR-0028 (prompt cache), ADR-0035 (general agent path and `Discovery`), ADR-0037 (tool access levels), ADR-0047 (session command framework), ADR-0053 (per-session project root) and ADR-0055 (runtime client context).

### Why an ADR rather than a system note

`devdocs/README.md` (lines 27-32) defines `adr/` as one decision per file -- context, options considered, outcome and consequences -- in MADR form, while `system/` (lines 21-23) holds architecture and component contracts that explain how an existing subsystem works. This document is a choice among rejected alternatives, not a description of a shipped subsystem, so it belongs in `adr/`. `devdocs/system/session-commands.md` (lines 8-9) states the repository's own escalation rule: a command whose decision is hard to reverse may graduate to its own ADR. Every decision recorded here is hard to reverse -- dual invocation, search-path precedence and trust gating, the body held as session state rather than re-read per turn, a dedicated activation tool rather than plain file reads, and an always-on catalog. Finally, the decision reverses a recorded one: `backlog.md` (lines 421-429) records skills as "task-scoped, user-level artifacts, not project-specific", and this ADR adds project scope at the highest precedence. Reversing a recorded decision is exactly what an ADR exists to document. The component-contract detail therefore lives in this ADR's Decision Outcome, cross-referencing the existing system notes (`system/session-commands.md`, `system/prompt-conventions.md`, `system/mcp-permissions.md`) instead of duplicating them; when `/skills` is implemented, its catalogue entry is added to `system/session-commands.md`.

Open questions, deliberately not settled here:

* One loaded skill at a time, or several? The current lean is several, stacked as separate items, bounded by the concurrent cap above; neither the specification nor issue 656 settles it.
* Canonical location: whether `.agents/skills` is the durable project-scope name or one of several probed locations, and whether the user scope settles on the XDG paths (agentskills/agentskills#513).
* Package format: whether a vendor bundle is a package directory, a plugin (agentplugins/agent-plugins-spec#95 proposes a `<plugin>:<skill>` qualified name), or both.
* UI and CLI surface: whether the TUI and the web offer a skill picker, and whether a non-interactive client exposes a `--skill` flag like the headless flags for path checking.
* Whether the answer composer should also see the catalog, or only the loaded bodies.

Sources: the Agent Skills specification (https://agentskills.io/specification.md) and its home page (https://agentskills.io/home); agentskills/agentskills#656 (lazy progressive discovery of vendor-bundled skills: the search paths, the trust flow and the deferred namespacing); agentskills/agentskills#589 (system-level skill location, still open); agentplugins/agent-plugins-spec#95 (qualified skill names).

Repo files read for this decision: `devdocs/README.md`, `devdocs/adr-template.md`, `devdocs/backlog.md` (lines 380-470), `devdocs/system/session-commands.md`, `devdocs/system/mcp-permissions.md`, `devdocs/system/prompt-conventions.md`, `agent_pkg/klea_agent/schemas.py` (`DiscoveryItem`/`Discovery`, lines 740-771; `discovery_persistent`, line 1178), `agent_pkg/klea_agent/nodes/planner.py` (line 291), `agent_pkg/klea_agent/nodes/answer_from_results.py` (line 140), `agent_pkg/klea_agent/nodes/init_graph.py` (line 150), `agent_pkg/klea_agent/commands.py` (lines 337-342), `agent_pkg/tests/test_discovery.py`, `agent_pkg/tests/test_commands.py`, `agent_pkg/tests/test_planner.py`.
