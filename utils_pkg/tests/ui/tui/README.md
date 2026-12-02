# Permission HITL preview harness

`preview_permission_panel.py` mounts a real `PermissionPanel(FAKE_ASK)`
directly on the Screen -- the same parent the app mounts it on -- so the
panel's internal layout can be measured and tweaked in isolation:

* the scrolling `.hitl-text` region (`#perm-text`),
* the pinned `.hitl-footer` row, and
* the `.actions` button row inside it.

This is a MANUAL preview harness, not a test: the filename has no `test_`
prefix, so pytest never collects it and it stays out of the suite.  The
numbers it reports answer the layout question directly:

* slack INSIDE the text region when `text.region.height` exceeds
  `text.virtual_size.height` (or `text.max_scroll_y > 0`);
* slack AFTER the footer when
  `panel.content_region.bottom - footer.region.bottom > 0`.

Run every command below from the repository root.

## Headless measurement

```
timeout 180 uv run python utils_pkg/tests/ui/tui/preview_permission_panel.py --measure [--panel permission|review|input|state-edit]  # default: permission; --help lists panels
```

Exit status 0 is expected.  It prints, for 80x24 and then 120x40: the panel
`region` and `content_region`, the text `region`, `virtual_size` and
`max_scroll_y`, the footer and actions `region`, `slack after footer` and
`slack inside text`.  A fresh `PreviewApp()` is built per size on purpose: a
single app instance cannot be driven through `run_test()` twice (the second
session raises `WaitForScreenTimeout`).

## Interactive tweak loop

Two terminals.  In the first, start the Textual console:

```
uv run textual console
```

In the second, run the harness with hot reload:

```
uv run textual run --dev utils_pkg/tests/ui/tui/preview_permission_panel.py
```

This needs a real TTY, so it cannot be run headlessly.

## The .tcss tweak point

`utils_pkg/tests/ui/tui/preview_permission_panel.tcss` is the place to paste
candidate values; `--dev` hot-reloads it on save.  It currently declares only
the app-level rules

```
.actions { height: auto; margin-top: 1 }
.actions Button { margin-right: 2 }
```

and deliberately does NOT override `HitlDecisionPanel`, so the first
measurement reflects production CSS.  App-level CSS beats a widget's
`DEFAULT_CSS`, so a candidate override pasted here wins.

## Caveats

The real app also has a `#chat-panel` sibling (`width: 3fr; height: 100%`) and
a hidden `#query-input-frame`; both are omitted here, so absolute row counts
can differ from the app.  The internal split -- text region vs footer vs
slack -- is parent independent at a given panel height.
