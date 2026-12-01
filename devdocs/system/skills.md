# Skills: shared module and agent integration

Design: `devdocs/adr/0063-skills-loading-and-discovery.md`.  This page records
where the skills code lives after the extraction into the shared package, what
each module owns, and which parts deliberately stay agent-local.

## Why the split

Skills are session state that more than one app needs to read and render: a
skill is a directory with a `SKILL.md` file whose YAML frontmatter carries
`name` and `description` (plus optional `license`, `compatibility`, `metadata`,
and `allowed-tools`), and whose body is loaded on demand.  Parsing,
validation, search-path resolution, bounded body reads, and catalog rendering
are therefore graph-agnostic and live in `klea_utils`.  Everything that touches
agent state -- the loaded-skill items in `discovery_persistent`, the
`activate_skill` tool, the `/skills` command, and the Planner prompt block --
stays in `klea_agent`.

The shared package depends only on the standard library and PyYAML.  It
imports nothing from `klea_agent`.

## Package layout (`utils_pkg/klea_utils/skills/`)

| Module | Responsibility | Exported symbols |
|--------|----------------|------------------|
| `__init__.py` | Package marker only: the module header, a docstring, and a module logger.  It imports no symbols and re-exports nothing. | None.  Callers import from the submodules below, not from the package root. |
| `models.py` | Value objects for a parsed skill, a loaded body, a scope, and a discovery result, plus the spec constants the apps read. | `SkillMetadata`, `SkillBody`, `SkillScope`, `SkillCatalog`, `SkillDiscoveryError`, and the constants `DEFAULT_BODY_CHAR_LIMIT`, `DEFAULT_MAX_LOADED`, `OMISSION_MARKER`, and the field caps (name, description, `MAX_COMPATIBILITY_LENGTH`) |
| `errors.py` | The exception raised when a frontmatter block fails validation. | `SkillValidationError` |
| `frontmatter.py` | Reads the leading `---` block, parses it as YAML, and validates the result (including the `name`/directory agreement rule). | `parse_skill_frontmatter`, `validate_skill` |
| `discovery.py` | Builds the search-path list, scans it for skill directories, records shadowed and invalid skills, and resolves a requested name. | `discover_skills`, `resolve_skill`, `default_skill_search_paths` |
| `loading.py` | Reads a skill body and bounds it. | `load_skill` |
| `rendering.py` | Renders the skill catalog block for the Planner prompt only; `/skills list` builds its own listing. | `render_skill_catalog` |
| `state.py` | Session-state helpers over a discovery collection that is shaped like the agent's. | `remove_skill_items` |

The spec constants live in `models.py` so both packages read one number:
`DEFAULT_BODY_CHAR_LIMIT` (characters of body text kept per loaded skill),
`DEFAULT_MAX_LOADED` (concurrent loaded skills), `OMISSION_MARKER` (the marker
appended to a truncated body), and `MAX_COMPATIBILITY_LENGTH` (the optional
`compatibility` field), together with the name and description length caps.

## Contracts

### `discover_skills` and `resolve_skill`

`discover_skills(project_root=...)` scans the search paths in precedence order
(project, the configured `AGENT_SKILLS_PATH`, user XDG, system XDG), keeps the
first occurrence of a name, and reports later ones as shadowed.  It reads only
the frontmatter: a body is never opened during discovery, and an invalid skill
is recorded without being loaded.  A missing search path is skipped silently.
The result is a `SkillCatalog`; `default_skill_search_paths()` returns that
ordered, de-duplicated list.

`resolve_skill(name, ...)` returns the metadata for a known skill and raises
with a close-match suggestion when the name is unknown, so the caller can turn
the miss into an actionable error.

### `SkillBody`

`load_skill(name, ...)` returns a `SkillBody` with exactly four fields --
`name`, `body`, `scope` and `path` (`utils_pkg/klea_utils/skills/models.py`):
the skill name, the body text with the frontmatter stripped, its discovery
scope, and the `SKILL.md` path.  There is no truncation field.  The body is
kept to `DEFAULT_BODY_CHAR_LIMIT` characters; a longer body is cut at the limit
and an `OMISSION_MARKER` is appended so the model can see that text was
dropped, and the caller derives truncation from that trailing marker.  A body
of exactly the limit is kept whole and carries no marker.

### `render_skill_catalog(skills, *, heading, intro)`

Renders one entry per discovered skill from `name` and `description` only,
never from a body.  `heading` is the section heading.  `intro` is optional
lead-in text placed under the heading; when it is empty or whitespace-only it
is omitted rather than rendered as a blank paragraph.  With no skills
discovered the function returns an empty string, so callers can drop the
section entirely instead of emitting an empty heading.

The block feeds the Planner prompt only: `Planner._get_skill_catalog` fills the
`{skills_block}` placeholder in `Planner_user.md`.  `/skills list` does not call
it; the command builds its own listing from `_loaded_skill_names`
(`agent_pkg/klea_agent/commands.py`).

### `remove_skill_items`

Removes the skill-tagged items from a discovery collection and leaves the
instruction items untouched.  It honours the explicit `is_skill` flag, tolerates
a collection with no items, and returns the number of items it removed as an
`int` -- the shared half of `/skills unload` and `/skills clear`.

## Discovery to activation

```mermaid
flowchart TD
    A["search paths: project, AGENT_SKILLS_PATH, user XDG, system XDG"] --> B["discover_skills(project_root=...)"]
    B --> C{"frontmatter valid?"}
    C -- no --> D["recorded as invalid, body never read"]
    C -- yes --> E["SkillCatalog: first path wins, later ones shadowed"]
    E --> F["render_skill_catalog(skills, heading=..., intro=...)"]
    F --> G["skills_block in the Planner user prompt"]
    G -- "tool call: activate_skill(name)" --> H["resolve_skill(name)"]
    E --> H
    H -- "unknown" --> I["is_error result with a close-match suggestion"]
    H -- "known" --> J["load_skill(name) -> SkillBody, bounded"]
    J --> K["discovery_persistent skill item, origin=skill"]
    K --> L["resident context for later turns"]
    M["/skills load, unload, clear"] --> K
    M --> N["remove_skill_items"]
    N --> K
```

The two entry points meet on the same loader: the Planner path goes through the
`activate_skill` tool, the explicit path through the `/skills` command, and both
write the same skill-tagged item.

## What stays agent-local

| Concern | Location | Why it is not shared |
|---------|----------|----------------------|
| `activate_skill` tool | `agent_pkg/klea_agent/skill_tool.py` (`register_agent_tools`) | Agent-local tool with `server=None`; it writes agent state and must run in process. |
| In-process dispatch | `KleaAgent._run_tools_with_skills` | The bundled server is a separate stdio subprocess and cannot write agent state, so skill calls are served before MCP dispatch. |
| `/skills` command | `agent_pkg/klea_agent/commands.py` (`list`, `load`, `unload`, `clear`) | Server-side `session-state` command: it mutates `discovery_persistent` and makes no model call. |
| Planner prompt block | `Planner._get_skill_catalog`, `Planner_user.md` `{skills_block}` | Prompt composition is agent-specific; the block sits in the user prompt so the system prefix stays cache-stable. |
| `SkillsConfig` | `agent_pkg/klea_agent/config.py` | Agent configuration surface. |
| `DiscoveryItem.origin` | `agent_pkg/klea_agent/schemas.py` | The `origin="skill"` tag and the refresh rule that keeps skill items alive are agent state semantics. |

## Testing

`utils_pkg/tests/test_skills.py` covers the shared surface: parsing and
validation (including the boundary lengths and the name/directory rule),
discovery (shadowing, invalid skills, frontmatter-only reads, search-path order
and de-duplication), `resolve_skill` suggestions, body bounding and the omission
marker, `remove_skill_items`, and every `render_skill_catalog` shape.  Run it
from `utils_pkg` with `python -m pytest tests/test_skills.py`.

The agent-side tests (`test_skill_tool.py`, `test_commands.py`,
`test_planner.py`, `test_discovery.py`) import `klea_utils.skills`, so they need
the sibling package on the path:
`PYTHONPATH=../utils_pkg python -m pytest tests/test_skill_tool.py`.
