.. _storage:

=======
Storage
=======

Klea writes runtime state -- session databases, LangGraph checkpoints,
web client pointers and logs -- to per-application directories.  This
page describes where that data lives, how long it is kept, and how to
reclaim space.

Where Klea stores its data
--------------------------

Klea keeps its runtime state in a per-application storage root inside
the platform user-data directory:

* Linux: ``~/.local/share/<app>/`` (honouring ``XDG_DATA_HOME``)
* macOS: ``~/Library/Application Support/<app>/``
* Windows: ``%LOCALAPPDATA%\<app>\``

The ``<app>`` directory is the CLI or server name, for example
``klea-rag``, ``klea-rag-tui``, ``klea-rag-web``, ``klea-agent``,
``klea-agent-tui`` or ``klea-agent-web``, so the RAG and agent frontends
do not overlap.

The agent backend's storage root (checkpoint database, session database,
lockfile and logs) can be relocated with the ``KLEA_AGENT_HOME``
environment variable.  This is an isolation override, not a way to run
two backends against one home: give a second backend its own directory
instead of sharing one.

Session and checkpoint databases
--------------------------------

Two SQLite databases hold the chat state:

* ``sessions.db`` -- the session store: one row per chat, used to list,
  resume and delete a user's chats.
* ``checkpoints.db`` -- the LangGraph checkpoint store: the graph state
  of every run, so a run can be paused and resumed with its state
  intact.

Both live under the storage root described above, or under
``KLEA_AGENT_HOME`` for the agent backend.  The chat history itself is
held here and is not duplicated in the web client's per-browser files.

Web client storage
------------------

The NiceGUI web clients (``klea-rag web``, ``klea web``) keep a small
per-browser-session identity file so that a returning browser is linked
back to the same user.  The files are written to a per-app platform
user-data directory:

* Linux: ``~/.local/share/<app>/nicegui/``
* macOS: ``~/Library/Application Support/<app>/nicegui/``
* Windows: ``%LOCALAPPDATA%\<app>\nicegui\``

(honouring ``XDG_DATA_HOME``), and are named
``storage-user-<session-id>.json``.  The ``<app>`` is ``klea-rag-web``
for ``klea-rag web`` and ``klea-agent-web`` for ``klea web``, so the two
frontends do not overlap.

Each file stores only a pointer to server-side state::

    {"user_id": "...", "dark_mode": false, "chat_id": "..."}

The chat history itself lives in the server's session store (see
`Session and checkpoint databases`_), and is not duplicated here.

These files are **never deleted automatically**.  NiceGUI prunes stale
sessions from its in-memory store but leaves the JSON files on disk, so
they accumulate over time and survive server restarts.  **Do not delete
the per-app ``nicegui/`` directory manually** -- it holds the ``user_id``
pointer that links the browser to server rows in ``sessions.db``.
Removing it mints a new ``user_id`` and **orphans** previous chats: they
remain in ``sessions.db`` / ``checkpoints.db`` but the list-chats lookup
for the new user no longer finds them.  Only delete ``nicegui/``
**after** you have deleted the session from the frontend (see `How to
delete chats`_), when there is nothing left to orphan.

Deployments that need a custom location (e.g. a persistent volume on
HuggingFace Spaces) can set the single environment variable
``NICEGUI_STORAGE_PATH`` to an absolute directory, for example
``NICEGUI_STORAGE_PATH=/data/nicegui``.  When set it takes precedence
over the per-app default.  The legacy ``.nicegui/`` directory next to the
working directory is no longer used; if it exists from an older install
it can be removed after confirming files have been recreated in the new
location.

Logs
----

Klea logs to a rotating per-app file (1 MB x 5 backups) at
``~/.local/share/<app>/<app>.log`` (Linux),
``~/Library/Application Support/<app>/<app>.log`` (macOS), or
``%LOCALAPPDATA%\<app>\<app>.log`` (Windows).  The console shows
``INFO``; the file captures ``DEBUG``.  See :ref:`logging` in
:doc:`install` for the full per-CLI table.

For the agent backend, setting ``KLEA_AGENT_HOME`` relocates its log
(along with the checkpoint and session databases and the lockfile) to
that directory; the TUI and web client logs stay in their own per-app
directories.

Klea does not delete your data automatically
--------------------------------------------

Klea, through LangGraph checkpointing, persists all session data: every
run's state is written to ``checkpoints.db`` and every chat to
``sessions.db``.  Nothing prunes these databases -- completed runs,
superseded checkpoints and old chats are kept indefinitely, so both
files grow steadily with use.

Monitor the size of your storage root -- for example with ``du -sh`` on
Linux and macOS, or by checking the folder properties on Windows -- and
delete chats you no longer need to reclaim space.  There is no automatic
retention policy: reclaiming disk is an explicit action you take.

How to delete chats
-------------------

Delete a chat from the interface that owns it; the deletion removes the
session rows and the checkpoints for that chat:

* In the web UI, use the **Delete user session** action.
* In the TUI, use the session picker to delete the session (see
  :doc:`components/tui`).
* From the chat interface, ``/sessions delete`` removes the current
  session (see :doc:`components/commands`).

Only once the session has been deleted from the frontend is there
nothing left to orphan, and the matching
``nicegui/storage-user-<session-id>.json`` pointer can be cleaned up.
Deleting the pointer first leaves the chat unreachable under the old
``user_id``.

Vector stores are separate
--------------------------

RAG vector stores (``chroma:``, ``qdrant:``, ``pgvector:``) and BM25
pickle stores live at the paths you specify in the domain config; they
are not stored in the session database.  Deleting chats does not touch
them, and they are unaffected by ``KLEA_AGENT_HOME`` and
``NICEGUI_STORAGE_PATH``.

See also
--------

* :doc:`install` -- dependency extras, environment variables, and the
  full per-CLI log table
* :doc:`troubleshooting` -- common pitfalls, store diagnostics and log
  locations
