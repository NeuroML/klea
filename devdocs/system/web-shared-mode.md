# Web shared mode

This note records the ``--shared`` contract for the Klea web clients: what it
pins, where each gate lives, why it is an explicit flag, and what it does not
cover.  It covers the change that added the flag to the shared client CLI and
the NiceGUI components.

## Purpose and rationale

``--shared`` is an explicit operator opt-in for a hosted instance visited by
more than one person (for example a HuggingFace Space).  A visitor must not be
able to terminate the container, widen tool access, or move the project root
that file tools operate in.

Auto-detection is deliberately avoided:

- A container runs the backend API and the web UI on the same host, so
  loopback detection cannot distinguish a deployed container from a local
  developer session.
- A local web UI pointed at a remote ``--server`` is still the operator's own
  frontend and must stay killable.

So the deployment opts in with the flag; nothing is inferred from the
environment or from the network topology.

## The contract

- The CLI sets ``KLEA_WEB_SHARED=1`` in the spawned web process.  In a
  non-shared launch it removes any inherited ``KLEA_WEB_SHARED`` so the flag
  is authoritative and cannot leak from the parent shell.
- ``is_shared_mode()`` in
  ``utils_pkg/klea_utils/ui/web/nicegui/components/context.py`` is the single
  reader.  It reads ``SHARED_ENV_VAR`` (``KLEA_WEB_SHARED``) and returns
  ``True`` only when the stripped value is exactly ``1``; unset, empty or any
  other value is ``False``.
- ``PageContext.exit_app`` is typed ``Callable[[], None] | None``; shared mode
  sets it to ``None`` from the header instead of registering the exit hook.

## CLI validation

All checks run in ``_run_web`` in ``utils_pkg/klea_utils/ui/cli.py`` before any
server spawn or child subprocess.  A rejected launch prints to stderr and
exits with status 1.

- A shared launch requires an explicit ``--storage-secret``: it is rejected
  when empty or whitespace-only, or when it equals the default
  ``klea-nicegui-secret-change-me`` (``_DEFAULT_STORAGE_SECRET``).
- ``--reload`` is rejected.
- A non-empty ``--user-id`` is rejected; shared mode uses per-browser identity.
- Browser auto-open is forced off regardless of the incoming value, so the
  child command carries ``--no-open``.
- The child environment gets ``KLEA_WEB_SHARED=1`` and any inherited
  ``KLEA_USER_ID`` is removed.  A non-shared launch removes any inherited
  ``KLEA_WEB_SHARED``.

## Consequences

- ``/exit`` fails with ``Exiting is not supported here.`` and the exit hook is
  never called.
- ``/cwd`` is refused with
  ``The project root is fixed by the server in shared mode.`` and is not
  forwarded to the graph.
- Any ``/access`` argument other than exactly ``read_only`` is refused with
  ``Tool access is pinned to read-only in shared mode.`` and is not forwarded.

## Gating points

- ``utils_pkg/klea_utils/ui/web/nicegui/components/header.py``: when shared,
  sets ``ctx.exit_app = None`` and skips the ``power_settings_new`` exit
  button; the dark-mode button stays.  Non-shared keeps the existing hook,
  confirmation dialog and button.
- ``utils_pkg/klea_utils/ui/web/nicegui/components/commands.py``:
  - ``_handle_exit`` returns the fail-closed
    ``CommandResult.fail("Exiting is not supported here.")`` in shared mode
    before looking up or calling the exit service.
  - ``handle_command`` refuses ``cwd`` and non-read-only ``access`` commands in
    shared mode before server forwarding; bare ``/access`` and
    ``/access read_only`` still pass through.
- ``agent_pkg/klea_agent/ui/web/access_ui.py``: in shared mode seeds
  ``ctx.query_extra["access_level"] = "read_only"``, registers chat-created and
  context hooks that pin each chat's ``access_pref`` to ``read_only``, and
  appends no selector to the status pane.
- ``agent_pkg/klea_agent/ui/web/project_root_ui.py``: in shared mode registers
  no project-root row.  Because ``/cwd`` is blocked, the backend's working
  directory remains the fixed root and no ``page.py`` change is needed.

## Limits

- This is containment, not authentication.  It keeps accidental clicks and
  casual misuse from stopping or widening a deployed instance; real
  multi-tenant isolation needs authentication and per-browser storage cleanup.
- Bare ``/access`` and ``/access read_only`` still forward to the graph, so a
  read-only render is not a substitute for the server's own access gate.
- A chat checkpointed before shared mode that already stores a ``project_root``
  is not rewritten; the root row is hidden but the stored value is left as is
  (recorded as a follow-up in ``devdocs/backlog.md``).

## Verification and references

- Tests: ``utils_pkg/tests/test_client_cli.py`` (``--shared`` routing and the
  ``_run_web`` env/validation cases), ``utils_pkg/tests/ui/web/test_web_ui.py``
  (``is_shared_mode`` and hidden exit button / ``None`` exit hook),
  ``agent_pkg/tests/ui/web/test_web_commands.py`` (``/exit`` refused in shared
  mode), and ``agent_pkg/tests/ui/web/test_web_ui.py`` (hidden access and root
  rows, pinned read-only access, blocked ``/access full`` and ``/cwd``).
- User docs: ``docs/components/web-ui.rst`` (Shared deployments section) and
  ``docs/guides/huggingface.rst`` (deployed launch command).
- Related ADRs: 0037 (access levels), 0047 (session commands), 0053
  (per-session project root).
- Follow-ups: ``devdocs/backlog.md``.
