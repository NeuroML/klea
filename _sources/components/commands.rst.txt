Session commands
================

Klea's frontends accept session commands: type ``/`` at the start of the
input for a menu of the available commands, then press Enter.  A command is
invoked by the user (not chosen by the model) and acts on the session itself
-- for example changing the agent's operating mode -- instead of being a
normal query.  Some commands use a model internally; the distinction is who
invokes them, not whether they use an LLM.

The frontend fetches the backend's server-side command catalogue
(``GET /commands``) and merges it with the commands it handles itself.  A
**client** command runs in the frontend; a **server** command is sent to the
graph, where a command node runs it.  An unknown command is reported in the
frontend and never sent, and a command's output is shown as a system block in
the chat.

Only the implemented commands are listed here (and offered in the ``/``
menu); more are planned in both groups.

.. note::

   Client commands are shared by the web UI and the TUI, except ``/stores``
   which the TUI offers only.  Server commands depend on the app's graph: the
   agent registers ``/mode``, ``/access``, ``/cwd``, ``/paths``, ``/mcp``,
   ``/skills``, ``/compact``, ``/init``, ``/pathcheck``, ``/pathcheck-stance``,
   ``/hitl`` and ``/plan``, while the RAG graphs register none yet.

UI commands (client)
--------------------

These run in the frontend.

.. list-table::
   :header-rows: 1

   * - Command
     - Usage
     - Where
     - Description
   * - ``/help``
     - ``/help [command]``
     - web, TUI
     - List the available commands, or show one command's usage.
   * - ``/new``
     - ``/new``
     - web, TUI
     - Start a new session.
   * - ``/rename``
     - ``/rename <name>``
     - web
     - Rename the current session.
   * - ``/model``
     - ``/model``
     - web, TUI
     - Open the model and API-key configuration.
   * - ``/stores``
     - ``/stores [list|remove <store>|enable <store>|clear|<path>]``
     - TUI
     - List this chat's configured stores, remove or re-enable one for the
       session, or set or clear its configuration file.
   * - ``/export``
     - ``/export``
     - web, TUI
     - Export the session transcript as Markdown: the web UI downloads it, the
       TUI writes ``<slug>.md`` in its current working directory.
   * - ``/sessions``
     - ``/sessions`` (TUI picker); ``/sessions [list]`` /
       ``/sessions switch <n|id>`` / ``/sessions delete <n|id>`` (web)
     - web, TUI
     - List the sessions (pinned first), switch the active session by number
       or id, or delete a session (with confirmation).  The TUI opens a picker
       that does all of this.
   * - ``/exit``
     - ``/exit``
     - web, TUI
     - Stop the frontend.  In the web UI this stops the server it launched and
       closes any active runs; in the TUI it stops any active run and quits.
       The web header's exit button and the TUI's :kbd:`Ctrl+Q` ask to confirm
       first; the ``/exit`` command does not.

A command may define **subcommands** (verbs); ``/help <command>`` lists them,
and the ``/`` menu autocompletes them.

Graph commands (server)
-----------------------

These are sent to the graph and run there.

.. list-table::
   :header-rows: 1

   * - Command
     - Usage
     - Description
   * - ``/mode``
     - ``/mode [general|scientific]``
     - Show or set the agent's operating mode (see :doc:`agent`); with no
       argument it reports the current mode.  Once a session has run a
       general-mode task turn, upgrading to scientific mode in the same session
       is refused with ``mode_upgrade_refused``; an explicit downgrade to
       general is recorded on the mode and leaves earlier scientific records
       untouched.
   * - ``/access``
     - ``/access [read_only|full]``
     - Show or set the tool access level; with no argument it reports the
       current level.
   * - ``/cwd``
     - ``/cwd [path]``
     - Show or set the session project root -- the directory the file tools
       operate in and the default permission boundary.  The path must be an
       existing directory; with no argument it reports the current root.  This
       changes the path root for file tools and discovery; it does not change
       the tool server's environment or Python interpreter (the TUI client
       context controls those).
   * - ``/paths``
     - ``/paths`` / ``/paths list`` / ``/paths add <dir>`` /
       ``/paths remove <path>``
     - Show or manage the session's path approvals.  A bare ``/paths`` opens
       the editor; ``add`` requires an existing directory outside the project
       root, and ``remove`` revokes an exact directory or sensitive-file
       approval.  The project root changes with ``/cwd``, not ``/paths``.
   * - ``/mcp``
     - ``/mcp [list|enable <server>|disable <server>]``
     - List the configured MCP servers and their tools, or enable/disable a
       server for this chat.  A disabled server's tools are hidden from
       planning and refused if called.
   * - ``/skills``
     - ``/skills`` / ``/skills list`` / ``/skills load <name>`` /
       ``/skills unload <name>`` / ``/skills clear``
     - Show or manage the skills loaded into the session.  A bare ``/skills``
       (or ``list``) reports the skills loaded in this session; ``load``
       injects a skill's body into the session, ``unload`` removes one and
       ``clear`` removes them all.  The ``skills`` config block sets
       ``max_loaded`` (how many skill bodies may be loaded at once) and
       ``body_char_limit`` (how much of each body is injected); the Planner's
       skill tool uses the same bounds.
   * - ``/compact``
     - ``/compact``
     - Summarise and shorten the conversation memory now (Agent, when
       conversation memory is enabled).  The outcome is shown in the inspection
       pane.
   * - ``/init``
     - ``/init``
     - Generate project guidance (``AGENTS.md``) for the current project so
       future sessions pick up its conventions (Agent, full access).
   * - ``/pathcheck``
     - ``/pathcheck <strict|declared|off>``
     - Set the session's path-check mode.  The mode argument is required; with
       no argument the command replies with a usage error.
   * - ``/pathcheck-stance``
     - ``/pathcheck-stance <deny|allow>``
     - Set what happens when a path check cannot be resolved.  The stance
       argument is required; with no argument the command replies with a usage
       error.
   * - ``/hitl``
     - ``/hitl <on|off>``
     - Turn human-in-the-loop approvals on or off.  The on/off argument is
       required; with no argument the command replies with a usage error.
   * - ``/plan``
     - ``/plan [markdown|mermaid] [path]``
     - Export the current plan; with no argument it reports whether a plan
       exists and how many steps it holds.
   * - ``/plan markdown``
     - ``/plan markdown [path]``
     - Write the plan as Markdown -- the goal, every step's number, status and
       success criteria, the dependencies and the plan history -- to
       ``<chat-name>-plan.md`` in the session project root (the directory ``/export``
       writes to), or to ``path``.  In scientific mode the file also carries
       each step's evidence and claim-verification records, bounded and omitted
       when absent, with any records not tied to a current plan step listed at
       the end.
   * - ``/plan mermaid``
     - ``/plan mermaid [path]``
     - Write the plan as a Mermaid diagram of its steps and dependencies to
       ``<chat-name>-plan.mmd`` in the session project root (the directory ``/export``
       writes to), or to ``path``.  The
       diagram is a concise overview that cross-references the Markdown file.

``/init`` writes ``AGENTS.md`` in the project directory, so its file-write
needs the ``full`` tool access level; ``/compact`` is offered only when
conversation memory is enabled (see :doc:`agent`).  ``/paths`` edits
thread-scoped approvals only; use the permission prompt for a new sensitive
file, and ``/cwd`` to change the project root.

Disabling commands
------------------

A deployment can disable commands with ``general.commands.disabled`` (a list
of command names) in the agent config; a disabled command is neither offered
nor runnable.

.. seealso::

   * :doc:`web-ui` -- the web interface, including the command menu
   * :doc:`tui` -- the terminal interface, including the command menu
   * :doc:`agent` -- the agent and its operating modes
   * :doc:`../install` -- configuration
