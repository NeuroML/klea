# RAG release checklist

Status: procedure for cutting a `klea_utils` and `klea_rag` release.
`klea_agent` and `neuroml_mcp` (now in the separate neuroml_mcp repository) stay unreleased (see `CHANGELOG.md`).

Scope of this note: the procedure, plus a short comment in
`.github/workflows/python-publish.yml` that marks which trigger goes
to TestPyPI. The publish behaviour itself stays as it is.

The workflow builds one package folder from the name in the tag
(`klea_utils` -> `utils_pkg`, `klea_rag` -> `rag_pkg`) with `uv build`.
A manual run (`workflow_dispatch`) uploads that build to TestPyPI.
A tag push uploads it to PyPI. Releases are cut with tags only; this
repo does not use GitHub Releases for publishing (a monorepo with
per-package tags). The tag version is not compared with `version` in
`setup.cfg`, so those two have to be checked by hand.

## Before the tag

- [ ] Check the last release tags (`git tag -l 'klea_utils-v*'
      'klea_rag-v*' --sort=-v:refname`). If `klea_utils` changed since
      its last tag, release it first. Then set a minimum on the RAG
      dependency. Today `rag_pkg/setup.cfg` has `klea_utils[rerank]`
      with no version; after a utils `X.Y.Z` tag that line becomes
      `klea_utils[rerank]>=X.Y.Z`.
- [ ] Bump `version` in `utils_pkg/setup.cfg` and `rag_pkg/setup.cfg`
      for each package that is shipping. The tag pushed later has to
      be that same number (`klea_rag-vX.Y.Z` for `version = X.Y.Z`).
- [ ] Check `CHANGELOG.md` is up to date for this release. Tagged
      releases share one heading for `klea_utils` / `klea_rag`. A
      `klea-agent` pass over the git log since the last tags can help
      catch missing entries.
- [ ] CI is green on the commit that will be tagged. If that commit
      changes `docs/` or a package, the docs workflow is green too
      (`sphinx-build -W docs docs/_build` in
      `.github/workflows/docs.yml`). That workflow runs on push to
      `development` and `main`.

## TestPyPI

Run this from the commit whose `setup.cfg` version you are testing.
Actions -> "Upload Python Package" -> Run workflow. Pick `klea_utils`
first when utils is part of this release, then `klea_rag`. That run
uploads to TestPyPI (see the comment on `workflow_dispatch` in
`.github/workflows/python-publish.yml`). TestPyPI rejects a file
version that is already there, so the dry-run version has to be one
TestPyPI does not have yet.

- [ ] In a fresh virtualenv, install the TestPyPI build and take every
      other dependency from PyPI. Either:

      ```
      pip install \
        --index-url https://test.pypi.org/simple/ \
        --extra-index-url https://pypi.org/simple/ \
        "klea-rag[chroma,nicegui,tui]"
      ```

      or with uv:

      ```
      uv pip install \
        --index-url https://test.pypi.org/simple/ \
        --extra-index-url https://pypi.org/simple/ \
        "klea-rag[chroma,nicegui,tui]"
      ```

- [ ] `pip show klea-utils` and `pip show klea-rag` report the versions
      just uploaded. When both indexes have a copy, this is the check
      that the fresh env did not keep an older `klea-utils` from PyPI.
- [ ] `klea-rag --help` and `klea-rag-serve --help` run. When utils
      shipped in this release, `klea-stores-create --help` and
      `klea-mcp --help` run too.
- [ ] Start the server against a store built by the previous release.
      `--profile` is a file name, not a path: `klea_rag` loads
      `klea_rag.json` from the working directory. Store paths inside
      that file are also relative to the working directory
      (`chroma:../../deployments/huggingface/store/nml-elife` from
      `rag_pkg/example-configs`). That store is local data; it is not
      in the git checkout. Use it when it is already on disk, and use
      the same embedding model the store was built with. Otherwise
      point a profile at any Chroma folder from the last release.

      ```
      cd rag_pkg/example-configs
      klea-rag-serve --profile klea_rag
      ```

      In a second terminal:

      ```
      curl http://127.0.0.1:8005/health/ready
      ```

      `curl` returns 200. The server loads stores during startup, before
      it reports ready, so a missing store fails this check.
- [ ] Send one real query. The models come from `rag.env` in that same
      directory. The JSON profile is the stores. A 200 with a `result`
      is the pass.

      ```
      curl -s http://127.0.0.1:8005/query \
        -H 'content-type: application/json' \
        -d '{"query":"What is NeuroML?","chat_id":"release-smoke","user_id":"release"}'
      ```

- [ ] `klea-rag web` opens (the `nicegui` extra). `klea-rag`, or
      `klea-rag tui`, opens (the `tui` extra). Bare `klea-rag` is the
      Textual TUI. The old `klea-rag cli` subcommand is gone.

## Manual checks

These are done by hand on the TestPyPI install.

- [ ] User-facing docs (`docs/guides/`, `docs/cli/`, `docs/components/`)
      and the API docs (`docs/api/`) match this release. A green docs
      build only means the pages compile.
- [ ] In the fresh virtualenv:

      ```
      pip-audit
      ```

      Nothing it reports blocks the release.
- [ ] Code security audit of this release. How to run it is still open
      (`klea-agent`, or a dedicated AI / non-AI tool). Until that is
      decided, note what was tried in the release notes.
- [ ] Update a free HuggingFace Space from `docs/guides/huggingface.rst`,
      send one query, then delete the Space.
- [ ] One query each with a HuggingFace, OpenCode, Anthropic, and
      OpenAI model.
- [ ] Web and TUI: the dialogs and buttons work, including model and
      credential setup.
- [ ] Config and session data: after a restart, chats reload, and the
      inspection pane restores with them.
- [ ] Cancel a running query, and resume a failed one.
- [ ] Restart the web UI and the TUI. The same session is still there.
- [ ] Send stays blocked when a required model or API key is missing.
- [ ] One turn uses a tool, not only a plain chat reply.
- [ ] One `klea-rag-serve` with two clients (web and/or TUI) in
      parallel. Each client keeps its own chat without conflicts.
      (Agent: two `klea` TUI clients from different venvs against one
      `klea-serve` must show each TUI's own environment, not the
      server's. That check belongs on the agent release checklist.)

## Automated E2E tests and evaluation

TODO. Once the evaluation / E2E harness exists
(`system/agent-evaluation-harness.md`), add the commands that replace
the manual smoke and UX checks above. An AI-agent security review can
sit here too when that path is chosen.

## Tag

Tag the same commit that was smoked. Push the tag to `NeuroML/klea`.
Push the utils tag first when utils is in this release, then the RAG
tag. Each tag publishes only that package. Do not create a GitHub
Release for the tag: this monorepo publishes from tags only, and a
published Release would run the workflow a second time.

```
git tag klea_utils-vX.Y.Z
git push git@github.com:NeuroML/klea.git klea_utils-vX.Y.Z
git tag klea_rag-vX.Y.Z
git push git@github.com:NeuroML/klea.git klea_rag-vX.Y.Z
```
