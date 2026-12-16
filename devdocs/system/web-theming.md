# Web UI theming: tokens, cascade layers, and the override contract

Status: implemented convention.  The token scheme and the
`@layer overrides` contract are in place; extend them rather than adding
ad-hoc colour CSS.

Last updated: 2026-09-15 (token refactor, commits `943033a3`, `b3a1c493`).

## Scope

The NiceGUI web UI shipped from `klea_utils.ui.web.nicegui` and composed by
apps (ADR-0031).  App-specific controls (e.g. the agent's operating-mode and
tool-access selectors in `agent_pkg/.../ui/web/`) use the same hooks.

## Why we do not replace Quasar's CSS

NiceGUI is a thin Python layer over Quasar (a Vue component framework) plus
Tailwind and `nicegui.css`.  Quasar's CSS is the *contract* for its
components (layout, drawers, tabs, dialogs, button internals): replacing it
breaks them.  Customisation therefore goes through, in order of preference:

1. Quasar CSS variables (brand tokens) -- highest leverage.
2. Tailwind utilities and `.classes()` / `.style()`.
3. A curated override sheet in the `overrides` cascade layer (below).

Quasar's SCSS variables (`$primary`) are not exposed because NiceGUI ships
precompiled Quasar, so the CSS-variable route is the practical equivalent.

## The cascade-layer rule (the non-obvious part)

NiceGUI declares a fixed layer order in its `index.html`:

```
@layer theme, base, quasar, nicegui, components, utilities, overrides, quasar_importants;
```

- Quasar's utilities (e.g. `.text-primary`) are `!important` inside the
  **last** layer, `quasar_importants`.
- Per the cascade spec, for `!important` declarations *earlier* layers win,
  and **unlayered** rules are the weakest.
- `ui.add_css()` injects an **unlayered** `<style>`, so a colour override
  like `.icon-btn { color: #424242 !important; }` is silently ignored: the
  widget keeps Quasar's fixed blue/grey.

**Rule:** colour/brand overrides must be wrapped in `@layer overrides { ... }`
so they sit before `quasar_importants`.  For normal (non-`!important`)
declarations the reverse holds - unlayered wins over layers - so
layout/structure/padding overrides work fine as plain `ui.add_css`.

## Token contract

`klea_utils/ui/web/nicegui/components/theme.py` (`_add_css_overrides`) installs
the tokens.  Light values live under `:root`; dark values override the *same*
custom properties under `body.body--dark`, so components reference one
variable and never need paired light/dark rules.

| Token | Light | Dark | Use |
|-------|-------|------|-----|
| `--klea-control` | `#424242` | `#e0e0e0` | icon buttons, inactive segmented option |
| `--klea-muted` | `#757575` | `#cfcfcf` | labels and secondary text |
| `--klea-hint` | `#9e9e9e` | `#bdbdbd` | faintest text (Quasar `text-grey-5`) |
| `--klea-surface` | `#e0e0e0` | `#161616` | bar surfaces (footer); Quasar sets no footer background |
| `--klea-pane-surface` | `#ffffff` | `#1d1d1d` | opaque sticky status-pane header surface (matches the `--q-dark` drawer grey in dark mode) |
| `--klea-bubble-user` | `#e8f0fe` | `#1e2a3a` | user transcript block surface |
| `--klea-bubble-tool` | `#f0f0f0` | `#262626` | tool transcript block surface |
| `--klea-bubble-system` | `#eef1f6` | `#23272e` | system transcript block surface (a client command's output) |
| `--q-primary` | `#1976D2` (Quasar default) | `#64b5f6` | primary brand colour |
| `--q-dark-page` | n/a (light theme) | `#1d1d1d` | dark page background, set to match the `q-dark` panels/drawers |
| `--klea-header-bg` | unset (falls back to `--q-primary`) | unset (falls back to `--q-primary`) | application header bar background (`.klea-header`) |
| `--klea-header-fg` | unset (falls back to `#ffffff`) | unset (falls back to `#ffffff`) | application header text and icon colour (`.klea-header`) |

The two `--klea-header-*` tokens are optional: they are not declared in
`:root`, so a theme that omits them emits no rule and the `.klea-header` rule
(inside the built-in `@layer overrides` sheet) uses
`var(--klea-header-bg, var(--q-primary))` and
`var(--klea-header-fg, #ffffff)`.  That keeps the header on the live Quasar
primary (including a `colors.primary` override and the dark-mode primary
lightening) with white text, exactly as before; a theme that sets either token
overrides it.  `theme_css()` emits a `light` token under `:root` and a `dark`
token under `body.body--dark` like the other `--klea-*` tokens, so the header
can have different colours in each mode.  The rule carries `!important`
because NiceGUI's `ui.header` colours the bar through a Quasar utility in the
later `quasar_importants` layer, as described in the cascade-layer section.

### Derived role tokens (phase 2)

Phase 2 stops hand-picking per-widget greys: the semantic roles are derived
from the TUI's role palette, so each role has exactly one definition and the
web tokens are derived from it.  A role therefore cannot drift between the
terminal and the web UI.  The derived tokens are installed by
`_add_css_overrides` in `theme.py` under `:root` and overridden under
`body.body--dark` exactly like the tokens above.

| Role token | TUI role | Use |
|------------|----------|-----|
| `--klea-hint` | `hint` | faintest inspector/status text (`.inspector-hint`, `.cred-status--muted`) |
| `--klea-muted` | `muted` | secondary text, inactive/unknown state (`.inspector-muted`) |
| `--klea-error` | `error` | credential failure text (`.cred-status--error`) |
| `--klea-current` | `current` | the item in progress or most recently reached in a status section; paired with the `font-bold` class, so the emphasis does not come from colour alone |

Always reference the role token, never a literal `#rrggbb`, so the role keeps
its light/dark pairing.

Notes:

- Redefining `--q-primary` under `body.body--dark` themes **every**
  primary-tinted widget at once (send button, active tab, Save, links) with no
  per-widget rules.
- **`--q-*` overrides need `!important`.**  NiceGUI auto-applies a `ui.colors`
  element (`klea_utils` never calls it), and its `colors.js` sets
  `--q-primary`, `--q-dark` and `--q-dark-page` **inline on `<body>`**
  (`document.body.style.setProperty`).  Inline normal declarations beat
  stylesheet declarations regardless of cascade layer, so the brand-token
  overrides in `theme.py` carry `!important`.  The `--klea-*` tokens are not
  set inline, so they need no `!important`.
- Quasar's grey **text** classes use fixed literals
  (`.text-grey-7 { color: #757575 !important; }`, not `var(--q-grey-7)`), so
  they cannot be tokenised via `--q-grey-*`; the ones we use are mapped onto
  the tokens in dark mode instead.
- Dark mode is the `body.body--dark` class (Quasar/NiceGUI).  Tailwind's
  `dark:` variant is configured as
  `&:where(body.body--dark, body.body--dark *)`, so `dark:` classes also work.
- Quasar's dark theme has two greys: `--q-dark-page` (#121212) paints the
  page/body, while `--q-dark` (#1d1d1d) paints `q-dark` panels and drawers.
  We set `--q-dark-page` to the panel grey so the page and its panels match.

### Shared glyphs and tool headers (phase 2)

Phase 2 also lifts the role glyph table out of the TUI: `klea_utils/ui/glyphs.py`
is now the single shared source (`UNICODE_GLYPHS`), reused by the web frontend,
so the two UIs cannot drift apart.  Accordingly, a tool-call header in
`chat_bubble.py` is prefixed with the success glyph -- or the failure glyph when
the tool result is an error -- and carries the matching positive/negative role
colours from the theme.

The status pane draws its status-section markers from the same table through
`role_marker(UNICODE_GLYPHS, role)`: each item is prefixed with its role's
marker, and an unknown or absent role gets `marker_plain`.  Every marker is
bracketed in both the Unicode and the ASCII table, so a marker reads as a marker
instead of as part of the item's own text.  Consecutive items in one section are
separated by a bottom margin on every item but the last -- no spacer elements,
and no space before the first item or after the last -- which matches the TUI's
blank line between steps.

### Layout hint on items blocks

Content blocks may carry a closed, backend-owned `layout` hint
(`ItemsBlock.layout`, currently `spaced` or `compact`).  Frontends resolve it
to their own native spacing -- the TUI emits a spacer line, the web UI applies
a margin class -- and must treat an unknown value as the default (`spaced`).
The hint is intent, not a style or CSS payload, so arbitrary style strings are
not accepted.

### Notice rendering (phase 3)

Phase 3 splits transcript rendering by role in `chat_bubble.py`: a **notice**
(a compact progress note) and **user** text are rendered as escaped plain text
through `ui.html(linkify_html(...), sanitize=True)`, so underscores, `#`, lists
and other Markdown markup stay literal; glyph placement follows the TUI: the pending `...` glyph precedes
a notice's header, while the success/failure (tick) glyphs are reserved for
tool-call headers; a notice with no header takes the pending glyph once on its
plain-text body.  Only **agent** and **tool** bodies keep the Markdown / `ui.code`
renderers.  This mirrors the TUI, where a notice is plain Rich text and only
agent/tool bodies pass through a Markdown renderer.

## Semantic classes

Prefer a semantic class over inline colours so the token applies in both
themes:

- `.icon-btn` -- neutral icon-only flat buttons (chat kebab, message copy,
  model settings).
- `.msg-expand` -- the labelled expand/collapse control of a chat block
  (`chat_bubble.py`): a flat button reading `Show more` / `Show less` instead
  of a bare icon, so the action is discoverable.  It is shown only when the
  body overflows its collapsed height (a block that fits is not expandable),
  and its label flips in place on toggle.  The collapsed label is prefixed
  with the truncation glyph (`overflow` in `klea_utils/ui/glyphs.py`), so the
  control also marks the body as clipped and drops the marker once expanded;
  the glyph comes from the shared table, never a literal.  Its text colour is
  the `--klea-control` token, so the rule is a colour rule in
  `@layer overrides`; the small, non-uppercase font and the reduced minimum
  height are plain layout values.  The overflow gate is the pure estimate in
  `content_overflows` (collapsed message height / one-line tool block), not a
  client-side measurement, so it is observable without a live DOM.
- The chat block footer is one row: the `.msg-expand` control first, then a
  right-aligned group holding the timestamp (`text-xs text-grey-5`) and the
  `.icon-btn` copy button.  The row is a plain layout flex row using
  `justify-between` with an always-emitted left slot, so the group stays
  pinned right whether or not the body carries a control.  These are layout
  utilities, so they stay unlayered; only the `--klea-control` colour rule
  needs `@layer overrides`.
- `.choice-row`, `.choice-label`, `.choice-btn`, `.choice-btn--active` -- the
  segmented single-choice control (`choice.py`); the inactive option is a
  Quasar `outline` button whose border follows the text colour
  (`currentColor`).
- `.footer-bar` -- the app footer surface (`--klea-surface`); Quasar's
  `.q-footer` has no background of its own, so the app pins one.  The
  shared footer component stacks the disclaimer and the footer text on this
  one line.
- `.status-pane` -- the status/panels drawer surface (`status_pane.py`): the
  drawer follows the built-in `--q-dark` panel grey, replacing the `bg-white`
  utility pair whose unlayered declaration beat its `dark:` variant; the rule
  is a colour rule in `@layer overrides`.  The pane's sticky header paints an
  opaque `--klea-pane-surface` background, so scrolled state sections no longer
  show through it.
- `.status-pane-header` -- the sticky header of the status/panels drawer
  (`status_pane.py`): it paints the opaque `--klea-pane-surface` token so the
  scrolling sections beneath it stay hidden while the pane scrolls.  This is a
  colour rule, so it lives in `@layer overrides`.
- `.models-group` / `.usage-group` -- the flush-left header rows of the model
  settings and usage sections (`status_pane.py`): a shared unlayered layout
  rule (`.q-item { padding: 0 !important; min-height: 0 !important; }`) makes
  the usage header flush left with labels like `mode:` and puts its chevron at
  the same right edge as the chat-name / Models chevron.  Both header slots
  wrap their content in the same full-width row
  (`ui.row().classes("items-center w-full no-wrap py-1")`), so the slot content
  fills the header and Quasar's trailing expand chevron is pushed to the right
  edge; without that row the usage chevron sat immediately after the
  content-sized label.  The chevron is positioned by the markup, not by an
  extra CSS rule.
- `.models-list` -- the bulleted list shared by `.models-group` and
  `.usage-group` (`status_pane.py`): one unlayered layout rule sets
  `padding-inline-start: 1rem` so both lists indent their markers identically.
- `.usage-group .models-sublist` -- the nested lists inside the usage section
  (`status_pane.py`): the usage tree nests one list per level -- provider >
  model > reasoning effort > usage lines -- and every nested level reuses the
  `models-sublist` class, so the rule matches that class at any depth
  (`.usage-group .models-sublist, .usage-group .models-sublist
  .models-sublist`).  It drops the marker and adds no extra padding, so the
  nested labels keep their own `pl-4` (model and effort) and `pl-8` (usage
  lines) indentation instead of being indented twice.  A plain
  (unlayered) layout rule: it sets layout only, so it stays outside
  `@layer overrides`, which is reserved for colour rules.
- `.chat-bubble--user` / `.chat-bubble--agent` / `.chat-bubble--tool` /
  `.chat-bubble--system` -- the full-width transcript block surfaces
  (`chat_bubble.py`): user tinted, agent transparent, tool neutral, system (a
  client command's output) a slightly different neutral.  Code/diff blocks
  keep the `ui.code` box; markdown bodies add `chat-markdown` with pre-wrap.
- `.chat-input` -- the chat textarea: `0.5rem` corner radius (not Quasar's
  pill) and a vertical resize handle.
- `.nicegui-code-noformat` -- strips the `ui.code` wrapper box/border/shadow
  and the copy button for the preformatted status block (the plan), so it
  reads as plain pane text; the inner layers are set to pre-wrap.
- `.inspector-entry-body` -- the body of one inspector entry (`inspector.py`):
  bounded to `40vh` with its own `overflow-y: auto`, so a long rendered
  details block scrolls inside the entry.  The inspector pane keeps its own
  scroll; `overscroll-behavior: contain` stops the entry's scroll from
  chaining into the pane.  This is a plain (unlayered) layout rule.
- `.status-entry-body` -- the body of one status-pane section
  (`status_pane.py`): the plan heading carries the full goal, wrapped across as
  many lines as it needs (a `...` marks only a single token wider than the wrap
  width) plus the completion metrics, and it sits above
  this body, so it stays visible while the plan's step list scrolls.  Each body
  carries a per-section inline `max-height` in
  `rem`, computed from that section's own content by the shared,
  frontend-neutral `section_budget_lines`
  (`klea_utils/ui/status_layout.py`, the same helper the TUI applies through
  `KleaScroll`).  This inline `max-height` is the one sanctioned inline style:
  the budget is per section, so the class sheet cannot express it, and it is a
  layout value (not a colour), so it needs no `@layer overrides` wrapper.  The
  class itself supplies the floor (`min-height: 4rem`), `overflow-y: auto` and
  `overscroll-behavior: contain`, so a long section scrolls inside itself
  instead of growing the drawer; the drawer's own `overflow-y-auto` stays
  authoritative for the pane.  Like `.inspector-entry-body`, these are plain
  layout declarations, so they stay unlayered.  The status collapsible (`.status-entry`) renders one line of space between its heading/summary and its body: `theme.py` gives `.status-entry-body` a `padding-top: 0.5rem`, so the body starts one blank line below the summary, matching the TUI's one-blank-row convention.
- `.inspector-hint` -- faint inspector label/annotation text; uses the
  derived `hint` role token (`--klea-hint`), so it stays faint in both
  themes.
- `.inspector-muted` -- secondary inspector text (paths, counts, inactive
  values); uses the derived `muted` role token (`--klea-muted`).
- `.cred-status--error` -- credential state text for a failed/absent
  credential; uses the derived `error` role token (`--klea-error`).  This is
  a colour rule, so it lives in `@layer overrides`.
- `.cred-status--muted` -- credential state text for an unknown/inactive
  credential; uses the derived `hint` role token (`--klea-hint`).  Also a
  colour rule in `@layer overrides`.
- `.hitl-ask` -- the HITL ask container scope (`chat_area.py`, `state_edit.py`):
  the ask's controls are keyed to it, so its rules never leak onto the
  transcript or the composer.  It is a plain flex column that sizes to its own
  content: it carries no `max-height` of its own and adds no `overflow: hidden`,
  so nothing clips the ask's own children and its layout never depends on the
  height of an ancestor.  Its `.hitl-ask-body` restores the `margin` and
  `line-height` that the code-block reset collapses, but the body itself neither
  scrolls nor carries any height cap.
- `.hitl-ask .hitl-ask-text` / `.hitl-ask .hitl-ask-footer` -- the scrolling
  prompt region and the pinned action controls of the web HITL forms: the
  review/input ask and the path-permission form (`chat_area.py`), and the state
  editor (`state_edit.py`).  The body sits in a `hitl-ask-text` column, which is
  the only region that scrolls: it carries a definite `40vh` `max-height`
  (`vh`, not a percentage, so it resolves without any ancestor height and does
  not depend on the pane's layout -- the same recipe as
  `.inspector-entry-body`) plus `overflow-y: auto` with
  `overscroll-behavior: contain`, so its scroll never chains into the
  transcript.  In the input ask the answer fields render inside that scrolling
  region directly under each question, one per `.hitl-question-set`, so the
  fields scroll with their questions while only the Answer/Cancel buttons stay
  in the `hitl-ask-footer` column; the review/permission and state-editor
  controls remain in the footer.  The footer sits directly below the text
  region in normal flow and is declared `flex: none`, so it never shrinks;
  because nothing clips the ask, those controls stay visible however long the
  prompt is and whatever the pane height.  Like `.status-entry-body` these are
  plain (unlayered) layout rules, not colour rules, so they need no
  `@layer overrides`.
- `.hitl-question-set` -- the wrapper around one question and its input in a
  multi-question ask.  Consecutive sets are separated by an adjacent-sibling
  `border-top` rule (`.hitl-question-set + .hitl-question-set`), so N
  questions give N-1 dividers (none above the first or below the last) with
  no extra divider element, mirroring the TUI's `Rule.hitl-question-divider`
  convention.  These are plain layout declarations, so the rule stays
  unlayered.
- The ask's free-text field reuses `.chat-input` (the composer textarea), so
  the `.chat-input .q-field__native` grow cap (`max-height: 40vh`) applies to
  the feedback field too: it starts one line high, wraps and grows to that cap.

All of these are styled in `theme.py`; call sites only add the class.

## Custom themes (`--theme`)

The custom theme mechanism is opt-in and lives outside the built-in sheet:
`klea_utils/web_theme.py` owns the schema, loader, validator and CSS
generator (with no NiceGUI imports, so the CLI can validate before
spawning), while `theme.py` applies the result to the page.

### CLI and delivery

`klea web --theme PATH` (and the `web` subcommand of any client built from
`make_client_app`) accepts a path to a JSON theme file.  The launcher:

1. expands `~` and resolves the path against the invoking working directory
   (before it `chdir`s into the app's NiceGUI directory);
2. rejects a missing file and validates the JSON/schema immediately,
   printing a file/field-specific message to stderr and exiting nonzero (no
   server or web child is spawned);
3. forwards the absolute path to the web process as the `KLEA_WEB_THEME`
   environment variable.

Omit `--theme` to keep the built-in defaults exactly as before.  The web
process also honours `KLEA_WEB_THEME` when it is set directly (read once per
process); the launcher is the normal entry point.

### File format

A theme is a JSON object; every section is optional:

```json
{
  "name": "Ocean",
  "colors": { "primary": "#0ea5e9", "secondary": "#0284c7" },
  "light": { "--klea-bubble-user": "#e0f2fe" },
  "dark": { "--klea-bubble-user": "#0c4a6e", "--q-primary": "#38bdf8" }
}
```

- `name` -- optional non-empty string (informational).
- `colors` -- optional map of Quasar color names to non-empty CSS color
  strings.  Standard names (`primary`, `secondary`, `accent`, `dark`,
  `dark_page`, `positive`, `negative`, `info`, `warning`) and custom names
  (`[A-Za-z][A-Za-z0-9_-]*`) are accepted.  The map is applied app-wide with
  `app.colors(**colors)` (NiceGUI >= 3.6.0) before the page is created.  If
  the installed NiceGUI has no `app.colors`, the web app logs a warning and
  emits the same colors as `--q-*` CSS overrides in `@layer overrides`.
- `light` / `dark` -- optional maps of design tokens to non-empty CSS color
  strings.  Allowed token names are listed in `ALLOWED_TOKENS`:
  `--klea-control`, `--klea-muted`, `--klea-hint`, `--klea-surface`,
  `--klea-pane-surface`, `--klea-bubble-user`, `--klea-bubble-tool`,
  `--klea-bubble-system`, `--klea-attention`, plus the brand tokens
  `--q-primary` and `--q-dark-page`.

Unknown top-level keys, unknown token names, non-string/empty values and
values containing `{`, `}`, `;`, `<`, `>` or newlines are rejected.  CSS
functions such as `var(...)` and `color-mix(...)` are allowed.

### Application and precedence

`theme.py` merges the theme into the existing override sheet: `light`
non-brand tokens go under `:root`, light brand tokens (`--q-*`) under `body`
with `!important`, and `dark` tokens under `body.body--dark` (with
`!important` for the brand tokens).  This uses the same `@layer overrides`
contract as the built-in sheet, so the dark values win over the light ones
in dark mode and unspecified tokens keep their built-in defaults (a partial
theme only overlays the keys it supplies).

When `colors.primary` is supplied and no dark `--q-primary` token is given,
the built-in dark-mode `--q-primary` fallback (`#64b5f6`) is suppressed so
the custom primary is not masked; an explicit dark `--q-primary` token still
wins.  Precedence is: CLI `--theme` > `KLEA_WEB_THEME` environment variable >
built-in defaults.  Unless the user has an explicit stored preference, the UI follows the
system colour-scheme preference (NiceGUI `ui.dark_mode()` auto mode, value
`None`); the header toggle pins and persists an explicit light/dark
override in `app.storage.user`.

## Adding a themed control (checklist)

1. Use a token (`--klea-control` / `--klea-muted` / `--klea-hint` /
   `--klea-surface`) or one of the derived role tokens (`hint`, `muted`,
   `error`) or, for brand colour, Quasar's `color=` prop (themed by
   `--q-primary`).
2. Put any colour rule that must beat Quasar in `@layer overrides`;
   layout/structure rules can stay unlayered.
3. If you override a `--q-*` brand token, add `!important` (the inline
   `ui.colors` values otherwise win).
4. Keep the rule in `theme.py` (one override sheet) and key it to a semantic
   class applied via `.classes(...)`.
5. Verify both themes by toggling dark mode.

## Pointers

- Implementation: `theme.py`, `choice.py`, `chat_bubble.py`,
  `status_pane.py`, `input_area.py`, `chat_list.py`.
- Custom theme schema/loader/CSS: `klea_utils/web_theme.py`; CLI option and
  validation: `klea_utils/ui/cli.py`.
- Layer order source: NiceGUI `templates/index.html` (the
  `quasar_importants` layer is deliberate).
- ADR-0031 (apps own API contracts and UI composition).
