Web interface
=============

Klea's web interface is a `NiceGUI <https://nicegui.io/>`_ frontend that
talks to the backend API.  It talks to the same backend as the :doc:`tui`,
so the sessions, models and graph state are shared.  It is started with
``klea-rag web`` (RAG) or ``klea web`` (agent), and is the interface used
by the hosted prototypes linked from the :doc:`home page <../index>`.

Project environment
-------------------

The web client runs in a browser, so it has no local tool environment to send
to the backend.  A web chat's bundled tools therefore use the backend
process's working directory, environment, and Python interpreter -- whatever
the server was launched with.

The per-chat **project root** is still session state: if ``/cwd <path>`` has
been set, web tool calls resolve relative paths, apply the permission
boundary, and read ``AGENTS.md``/``CLAUDE.md`` from that root; otherwise they
use the backend's working directory.  ``/cwd`` changes only the path root, not
the tool process's environment or interpreter.

If a chat is driven by both a TUI and the web UI, the tool server is respawned
when the frontend changes: a TUI run uses that terminal's context, while a web
run uses the backend's.  To give web chats a different tool environment, run a
separate backend from that environment (with its own ``KLEA_AGENT_HOME`` and
port); ``KLEA_AGENT_HOME`` alone relocates data, not the environment.

The layout has three parts: a left pane listing chat sessions, a centre
pane with two tabs (**chat** and **inspect**), and a right pane with
per-chat state (the **status pane**).  A single footer line carries the
disclaimer and the "Powered by" note.

Chat pane
---------

The chat pane is where you ask questions.  Each answer appears when the
turn completes (there is no live token typing) and is grounded in the
retrieved sources rather than the model's memory alone.

Messages render as full-width blocks: the user's prompt is tinted and shown
**verbatim** (no Markdown decoration, so underscores, ``#`` and line breaks
in URLs, paths or pasted code are preserved; bare URLs stay clickable), the
agent's reply is rendered as Markdown (code blocks, lists, tables), and file
changes the agent makes appear as their own diff blocks before the reply.
Tool results (file-edit diffs, command output) render as compact blocks
collapsed to a one-line preview that expands on click; an errored tool
block's title appears in red.

Long lines wrap, and the input box sits at the bottom and grows upward with
its content.  Use the status pane to choose the model for the chat.

Send is blocked until the models a run needs (and any required API
keys) are configured; the first run opens a **Choose models** prompt to set
them.  If a run fails with a recoverable error, an inline **Retry** action
resumes it from its checkpoint -- re-running only the failed step -- instead
of starting the query over.

.. figure:: /_static/images/20260916-klea-rag-chat.png
   :alt: Klea RAG web interface chat tab showing a question and a cited answer
   :width: 80%
   :align: center

   The chat pane: ask a question and receive a streamed, source-backed
   answer.

Status pane
-----------

The right pane summarises the current chat: its name, the model used
for each role (with a settings button to change them), running token
totals, and the per-step state sections that stream while the graph runs.
The token line shows the thread total and expands to one row per model,
each carrying that model's own usage.
Tool calls appear here as they run, marked ``running`` and replaced by
``ok``/``error`` when the round ends.  In the agent, the operating mode and
tool access level selectors appear here as well.

Inspection pane
---------------

The inspection pane is the transparency view.  It updates live as the graph
runs: each pipeline step appends an entry as it finishes -- for example
classification, retrieval, answering and evaluation -- with the step's
heading, how long it took, a short summary, and a collapsible **View
details** panel holding the raw structured data for that step.  That data
renders as syntax-highlighted JSON (multi-line string values such as
prompts are expanded for readability) with a copy button.  Entries are
grouped under a collapsible section per query (timestamp plus the query
text), and the pane keeps every query's section for the browser session
instead of clearing after each one.  This is what makes a Klea answer
inspectable: you can see which sources were retrieved and how the
pipeline arrived at its response.

.. figure:: /_static/images/20260916-klea-rag-inspection.png
   :alt: Klea RAG web interface inspect tab showing the per-step pipeline trace
   :width: 80%
   :align: center

   The inspection pane: the per-step trace behind the latest answer.

Sessions
--------

Use the left pane to start a new chat or switch between existing ones.
Hovering a session shows when it was created plus a truncated preview of its
first query, so similarly named chats are easy to tell apart.
``klea web`` opens the interface in your default browser on launch (pass
``--no-open`` on a headless or remote host), and accepts ``--continue`` or
``--resume <chat_id>`` to open the most recently updated or a specific session
on load.  ``/exit`` -- or the header's power button, which confirms first --
stops the server this client launched, closes any active runs, and closes the
browser tab on a best-effort basis.

Commands
--------

Type ``/`` in the input for a command menu.  ``/help`` lists the available
commands: the browser fetches the server's command catalogue and merges it
with the commands it handles itself.  A client-side command (such as
``/help``) runs in the browser; a server-side command (such as ``/mode``, the
agent's operating mode) is sent to the agent.  An unknown command is reported
locally and never sent.  See :doc:`commands` for the list.

Models and API keys
-------------------

The settings button opens the model dialog.  Each role's model is chosen
with a **provider** field, a **model** field, and an optional **custom
URL**, filled from the `models.dev <https://models.dev>`_ catalogue; free
text is accepted for models not in the catalogue.  **Manage API keys** opens
the provider-scoped credentials editor: keys are stored per provider on the
server, returned only in masked form, and expire after a period unused.

Human-in-the-loop
-----------------

In the agent, a run can pause for your input.  The ask replaces the composer:
while it is active the input box is hidden and the ask is shown in its place,
so you can still scroll the transcript: a plan awaiting review shows the plan
with **Continue** / **Revise with feedback** / **Cancel** controls, a plan
blocked on a missing fact shows one field per question, and a tool call that
would
touch a path outside the project directory (or a sensitive file inside it,
such as ``.env``) shows one **Once** / **Session** / **Deny** choice per path.
Answering (or requesting a revision) resumes the same run with its state
intact.  A long HITL prompt scrolls only its text, while the answer box and
its action buttons stay visible at the bottom; that holds for every ask,
including the path-approval form, which offers one **Once** / **Session** /
**Deny** choice per path.

Custom themes
-------------

The look of the web client can be changed with a JSON theme file passed to the
``web`` subcommand through ``--theme``.  The option lives in the shared client
CLI, so both ``klea web --theme ...`` and ``klea-rag web --theme ...`` accept
it; without ``--theme`` the built-in Klea theme is used unchanged.

.. code-block:: bash

   klea web --theme path/to/theme.json

A ``~`` in the path is expanded, and a relative path is resolved against the
directory the command is run from.  The file is validated before the web
server starts, and the resolved path is handed to the NiceGUI process through
the ``KLEA_WEB_THEME`` environment variable.

A complete example that mirrors the OpenSourceBrain colour scheme is available
for download: :download:`opensourcebrain.json <../themes/opensourcebrain.json>`.

Theme file format
~~~~~~~~~~~~~~~~~

A theme file is a JSON object; every key in it is optional.

.. code-block:: json

   {
     "name": "midnight-blue",
     "colors": {
       "primary": "#2563eb",
       "accent": "#7c3aed"
     },
     "light": {
       "--klea-bubble-user": "#eef2ff",
       "--klea-attention": "#b45309"
     },
     "dark": {
       "--klea-bubble-user": "#1e293b",
       "--klea-attention": "#fbbf24"
     }
   }

The keys are:

``name``
   Optional non-empty string naming the theme.  It is not used for styling.

``colors``
   Mapping of Quasar colour names to CSS colour strings, applied app-wide.
   The built-in names are ``primary``, ``secondary``, ``accent``, ``dark``,
   ``dark_page``, ``positive``, ``negative``, ``info`` and ``warning``;
   custom names must match ``^[A-Za-z][A-Za-z0-9_-]*$``.  Underscores in a
   name become hyphens in the resulting ``--q-`` token.

``light``
   Mapping of Klea CSS tokens to colour values, applied in both light and
   dark mode.

``dark``
   Same keys as ``light``, applied only in dark mode (``body.body--dark``),
   where it wins over ``light``.

The tokens accepted in ``light`` and ``dark`` are ``--klea-control``,
``--klea-muted``, ``--klea-hint``, ``--klea-surface``, ``--klea-pane-surface``,
``--klea-bubble-user``, ``--klea-bubble-tool``, ``--klea-bubble-system``,
``--klea-attention``, ``--klea-header-bg``, ``--klea-header-fg``,
``--q-primary`` and ``--q-dark-page``.

``--klea-header-bg`` sets the application header's background and
``--klea-header-fg`` its text and icon colour.  When either is omitted the
header falls back to the primary brand colour for its background and white for
its text, so existing themes are unchanged.  As with the other tokens the
values are plain CSS colour strings: write no ``!important`` in the theme JSON
(the client supplies it where needed), and set the tokens under ``light``
and/or ``dark`` to give the header a different colour in each mode.

Precedence
~~~~~~~~~~~~~~~~~~~~

A theme overrides only what it sets, so a partial theme leaves the other
defaults in place.  Setting ``colors.primary`` suppresses the built-in
dark-mode lightening fallback for the primary colour.  All overrides are
emitted into NiceGUI's ``@layer overrides`` stylesheet.

Validation errors
~~~~~~~~~~~~~~~~~~~~

The file is rejected when it is missing, is not valid JSON, is not a JSON
object, has unknown top-level keys or tokens, uses an invalid colour name,
has an empty colour value, or has a value containing ``{``, ``}``, ``;``,
``<``, ``>`` or a newline.  The error is printed to stderr and the command
exits with status 1 without starting the web server.

An omitted or empty ``--theme`` keeps the current default theming.

Dark mode
---------

The web client follows the operating system's colour-scheme preference by
default: it opens in auto mode, NiceGUI's ``ui.dark_mode()`` with no explicit
value, and switches between light and dark as the system preference changes.
The header's dark-mode button pins an explicit choice -- the first click from
auto selects dark, and later clicks flip between explicit dark and explicit
light -- and stores it in the browser's user storage so the choice is restored
on the next visit.  An explicit choice overrides the system preference; a
fresh session with nothing stored stays in auto mode.

Header logo
-----------

The header can show a logo to the left of the application title using the
``--logo`` option, which takes a path to a local image file.  The option lives
in the shared client CLI, so both ``klea web --logo ...`` and ``klea-rag web
--logo ...`` accept it.

.. code-block:: bash

   klea web --logo path/to/logo.png

A ``~`` in the path is expanded, and a relative path is resolved against the
directory the command is run from.  The file is validated before the web server
starts: a missing file or an unsupported image suffix prints an error to stderr
and the command exits with status 1.  The accepted suffixes are ``.png``,
``.jpg``, ``.jpeg``, ``.gif``, ``.svg``, ``.webp``, ``.ico``, ``.bmp`` and
``.avif``.

The resolved path is handed to the NiceGUI process through the
``KLEA_WEB_LOGO`` environment variable.  The image is rendered at a fixed
2rem height with its width scaled to preserve the aspect ratio; without
``--logo`` the header is unchanged.

Shared deployments
------------------

For a deployed instance visited by multiple people (for example a HuggingFace
Space), pass ``--shared`` to the ``web`` subcommand.  The option lives in the
shared client CLI, so both ``klea web --shared ...`` and ``klea-rag web
--shared ...`` accept it.  Shared mode makes the web client safe to expose: it
hides the header's power button and refuses ``/exit`` so a visitor cannot stop
the server or the container it runs in, pins tool access to read-only (the
access selector is hidden and ``/access`` refuses anything but ``read_only``),
and fixes the project root to the backend's working directory (the project-root
row is hidden and ``/cwd`` is refused).

Shared mode requires an explicit non-default ``--storage-secret``; an empty
value or the built-in default is rejected before the server starts.  It also
rejects ``--reload`` and ``--user-id`` (shared mode uses per-browser identity)
and disables browser auto-open.

.. code-block:: bash

   klea web --shared --storage-secret a-long-random-secret

Without ``--shared`` the behaviour is unchanged.

.. note::

   The screenshots on this page are captured from a local deployment and
   may lag the latest interface.

.. seealso::

   * :doc:`tui` -- the terminal interface over the same backend
   * :doc:`commands` -- the session-command catalogue
   * :doc:`../guides/create-and-use-rag` -- build a RAG system and
     query it through this interface
   * :doc:`rag` -- the pipeline the inspection pane exposes
