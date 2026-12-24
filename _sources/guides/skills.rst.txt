Skills
======

Overview
--------

A skill is a reusable set of instructions that Klea can load into a session
when it is needed.  A skill is a directory containing a ``SKILL.md`` file:
YAML frontmatter that names and describes the skill, followed by a Markdown
body holding the instructions themselves.  The directory may also ship
``scripts/``, ``references/`` and ``assets/`` subdirectories; other files and
directories are allowed too.

Klea reads only the frontmatter of every installed skill up front, so the
Planner can see a small catalog of available skills (name and description
only) without paying the cost of every body.  A body is read only when the
skill is activated, either by the model or by you.

A loaded body stays in the session: it survives a normal turn and a ``/cwd``
change, so it remains available for later questions.  How many bodies may be
resident at once is bounded by configuration (see `Configuration`_).

Discovery paths
---------------

Skills are searched for in this order, and the first match for a name wins:

1. **Project scope.** ``.agents/skills`` under the session's project root.
   A project skill overrides a user or system skill of the same name.
2. **``AGENT_SKILLS_PATH``.** A colon-separated list of directories; each
   entry is searched directly.
3. **User scope.** ``$XDG_DATA_HOME/agents/skills``, falling back to
   ``~/.local/share/agents/skills``.
4. **System scope.** ``<dir>/agents/skills`` for each directory in
   ``$XDG_DATA_DIRS``, falling back to ``/usr/local/share/agents/skills``
   and ``/usr/share/agents/skills``.

Within a search directory Klea looks for a ``SKILL.md`` in the directory
itself, in a skill directory directly below it, or in a skill directory inside
a package directory (two levels deep).  Dot-directories and ``__pycache__``
are skipped, and a search path that does not exist is skipped silently.

When two skills share a name, the copy found first wins (project over
``AGENT_SKILLS_PATH`` over user over system) and the later copy is ignored.  A
skill whose frontmatter fails validation is logged and never loaded, so an
invalid skill cannot enter a prompt.

Skill file format
-----------------

``SKILL.md`` is YAML frontmatter followed by a Markdown body.

Required frontmatter fields:

``name``
    At most 64 characters, using lowercase letters, digits and hyphens only,
    with no leading or trailing hyphen and no consecutive hyphens.  It must
    equal the name of the skill's parent directory.

``description``
    At most 1024 characters, non-empty, stating what the skill does and when
    it should be used.

Optional frontmatter fields:

``license``
    The skill's license.

``compatibility``
    At most 500 characters.

``metadata``
    A string-to-string map.

``allowed-tools``
    A space-separated list of pre-approved tools.

The body has no format restriction.  Keep the main file small and move detail
into ``references/`` so a loaded body stays within the character budget.

Loading a skill
---------------

There are two ways to load a skill, and both use the same loader, the same
name resolution and the same bounds.

Automatic loading by the model
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The Planner prompt carries a catalog built from the name and description of
every discovered skill, plus a one-line note that a skill can be activated by
tool call or by ``/skills load``.  When the model decides a skill is needed for
the task, it calls the ``activate_skill`` tool with the skill name.  Klea
resolves the name, reads and bounds the body, and adds it to the session as
resident context for later turns.

An unknown name produces an error that lists close matches.  The catalog is
omitted entirely when no skill is discovered, so an installation without
skills spends no prompt tokens on it.

Manual loading with ``/skills``
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

``/skills`` is a server-side session command.  It mutates the session state and
makes no model call:

.. list-table::
   :header-rows: 1

   * - Command
     - Effect
   * - ``/skills``, ``/skills list``
     - Report the skills loaded in this session.
   * - ``/skills load <name>``
     - Inject a skill's body into the session.  The reply names the skill's
       scope and says whether the body was truncated.
   * - ``/skills unload <name>``
     - Remove one loaded skill.  A name that is not loaded is reported, not
       treated as an error.
   * - ``/skills clear``
     - Remove every loaded skill from the session.

Loading an unknown name lists close matches.  Loading past the configured cap
is refused with a message asking you to unload a skill first, and loading a
skill that is already loaded is reported without duplicating it.

Configuration
-------------

The ``skills`` configuration block sets the bounds shared by both loading
paths:

``max_loaded``
    How many skill bodies may be loaded at once.  Defaults to 3.

``body_char_limit``
    How much of each body is injected, in characters.  Defaults to 20000.

A body longer than ``body_char_limit`` is cut at the limit and an omission
marker is appended, so it is visible in the prompt that text was dropped; the
command path also reports the truncation to you.

Example
-------

A minimal project skill lives at
``.agents/skills/release-notes/SKILL.md``:

.. code-block:: text

   my-project/
     .agents/
       skills/
         release-notes/
           SKILL.md

The file itself:

.. code-block:: text

   ---
   name: release-notes
   description: Draft release notes from merged pull requests. Use when asked to summarise a release.
   ---

   # Release notes

   1. Collect the merged pull requests since the last tag.
   2. Group them into Added, Changed and Fixed.
   3. Write one line per change, newest first.

Load it explicitly with:

.. code-block:: text

   /skills load release-notes

Once loaded, the body is part of the session and the answer prompt sees it for
later questions.  Remove it again with ``/skills unload release-notes``, or drop
every loaded skill with ``/skills clear``.

Troubleshooting
---------------

**The skill is not offered by the model.**
    Check that the directory name and the frontmatter ``name`` are identical
    and that ``description`` is present: a skill that fails validation is
    skipped and never appears in the catalog.

**A project skill is ignored.**
    A skill of the same name earlier in the search order shadows it.  Check
    the project scope first, then ``AGENT_SKILLS_PATH``, the user scope and the
    system scope.

**The loaded body looks cut off.**
    The body exceeded ``body_char_limit``.  Raise the limit in the ``skills``
    configuration block, or move detail into ``references/``.

.. seealso::

   :doc:`../components/commands` lists every command, including ``/skills``,
   and :doc:`create-and-use-rag` shows the wider guide style.
