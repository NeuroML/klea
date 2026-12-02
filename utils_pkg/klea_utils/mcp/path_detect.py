#!/usr/bin/env python3
"""
Layered path discovery for the client-side tool permission gate (ADR-0007).

The gate needs to know which filesystem paths a tool call would touch before
it dispatches.  Declared ``checkpaths`` alone only cover Klea-authored tools,
so discovery is layered and tool-agnostic:

* ``declared`` -- the tool's declared ``checkpaths`` argument values;
* ``expected`` -- paths the tools picker declared for the call;
* ``guess`` -- heuristic: argument names that look path-ish, plus path-like
  values (a shell command string is split with :func:`shlex.split` first).

Only paths that resolve outside the permitted roots (``project_root`` plus any
session-approved ``allowed_dirs``) become :class:`PathRequest` objects.  This
is advisory: a tool can ignore its arguments and touch any path at runtime;
only OS sandboxing confines it (ADR-0007).

See ``devdocs/system/mcp-permissions.md``.

File: klea_utils/mcp/path_detect.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail DOT com>
"""

import logging
import os
import shlex
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, NamedTuple
from urllib.parse import unquote, urlparse

from pydantic import BaseModel, Field

from klea_utils.mcp.access import DEFAULT_PATH_CHECK_MODE, PathCheckMode
from klea_utils.mcp.schemas import ToolInfo
from klea_utils.mcp.sensitive import is_sensitive
from klea_utils.mcp.tool_impls.permission import path_is_allowed, permitted_roots
from klea_utils.paths import is_absolute_path
from klea_utils.tool_args import is_command_argument_name, is_path_argument_name

logger = logging.getLogger(__name__)

#: Confidence that a discovered string really is a path, strongest first.
Confidence = Literal["declared", "expected", "guess"]

#: Display caps for permission prompts.  The full path and approval key stay in
#: the request; only the rendered labels are bounded so a pathological guessed
#: string cannot flood the ask.
MAX_PATH_DISPLAY_CHARS = 240
MAX_RAW_DISPLAY_CHARS = 160
MAX_ARGUMENT_PREVIEW_CHARS = 160

#: Longest non-command value scanned for path-like tokens.  A longer value is a
#: file body or a note, not a command line, so it is not scanned at all.
MAX_VALUE_SCAN_CHARS = 1000

#: Longest plan-step summary carried on a path request (display only).
MAX_STEP_SUMMARY_CHARS = 160

#: Most plan-step references carried by one request or one ask payload.
MAX_STEP_REFS = 8


def bounded_step_summary(text: str, max_chars: int = MAX_STEP_SUMMARY_CHARS) -> str:
    """Return a single bounded line for a plan-step summary.

    A path-permission ask can carry display-only plan-step context.  A step
    summary is model-authored prose, so it is whitespace-collapsed onto one
    line and cut at the end with an ASCII ``...`` when it exceeds *max_chars*.
    Unlike :func:`truncate_middle` the wording (the start of the text) matters
    here, so the cut is a tail cut.

    :param text: The raw step summary.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The bounded single-line summary.
    """
    collapsed = " ".join(str(text).split())
    if max_chars <= 0:
        return ""
    if len(collapsed) <= max_chars:
        return collapsed
    return collapsed[:max_chars].rstrip() + "..."


class StepRef(BaseModel):
    """One plan step a path request's calls serve (display only).

    Carried so the ask can say what work a requested path is wanted for.
    Neither field is ever a decision key: decisions still match on
    :attr:`PathRequest.approval_key`.

    :attr:`step_number` is the plan step the dispatching call was bound for;
    :attr:`summary` is its bounded, user-facing label.
    """

    step_number: int
    summary: str = ""


def normalise_step_refs(refs: Sequence[StepRef]) -> list[StepRef]:
    """Merge step references by step number, ordered and capped.

    Used when several calls serving different plan steps merge into one ask.
    The first summary seen for a step number wins (they describe the same plan
    step), the result is ordered by step number, and at most
    :data:`MAX_STEP_REFS` references are kept so a pathological plan cannot
    flood the ask.

    :param refs: The step references to merge.
    :returns: The de-duplicated, step-ordered, capped references.
    """
    by_number: dict[int, StepRef] = {}
    for ref in refs:
        by_number.setdefault(ref.step_number, ref)
    ordered = [by_number[number] for number in sorted(by_number)]
    return ordered[:MAX_STEP_REFS]


def truncate_middle(text: str, max_chars: int = MAX_PATH_DISPLAY_CHARS) -> str:
    """Truncate *text* in the middle, keeping its start and end.

    Used for display only.  The start (root/directory) and the end (filename)
    are the useful parts of a path; the omitted span is replaced with an
    explicit marker so a pathological guessed value is recognisable.

    :param text: The text to bound.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The text unchanged when short, otherwise a middle-truncated
        preview with an omission marker.
    """
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    head = (max_chars * 2) // 3
    tail = max_chars - head
    omitted = len(text) - head - tail
    return f"{text[:head]}...[{omitted} chars omitted]...{text[-tail:]}"


class _ArgumentPreview(NamedTuple):
    """A bounded window of an argument value around its detected token.

    :attr:`text` is the preview; :attr:`token_start`/:attr:`token_end` locate
    the token inside it (``-1`` when the token cannot be found in the value),
    :attr:`omitted_before`/:attr:`omitted_after` count value characters
    dropped at each side, and :attr:`token_line` is the token's 1-based line
    in the value.
    """

    text: str
    token_start: int
    token_end: int
    omitted_before: int
    omitted_after: int
    token_line: int


#: Shortest recovered fragment accepted as a preview anchor.  A single
#: character would match almost anywhere, so it is not worth anchoring on.
_MIN_ANCHOR_CHARS = 2


def _recover_anchor(text: str, token: str) -> tuple[str, int]:
    """Recover a locatable fragment of a token that is not a literal substring.

    Path discovery normalises a token before it becomes a request (shell
    syntax and quoting are stripped), so the recorded token is not always a
    literal substring of the argument value: a token derived from
    ``os.path.join`` can arrive as ``/.join``.  Recovering an anchor keeps the
    preview centred on the detected token instead of falling back to a plain
    middle truncation that hides it.

    Candidates are tried longest first: the token with shell syntax stripped,
    then its basename (the part after the last path separator).  The first
    candidate that occurs in *text* wins and its first occurrence is used, so
    two paths from one command produce comparable snippets.

    :param text: The stripped argument value.
    :param token: The detected (possibly normalised) token.
    :returns: The recovered fragment and its index in *text*, or ``("", -1)``
        when no candidate occurs in it.
    """
    stripped = token.strip().strip("(){}[]").strip("\"'")
    while stripped and stripped[-1] in ";|&":
        stripped = stripped[:-1]
    candidates: list[str] = [stripped] if stripped else []
    for separator in ("/", "\\"):
        if separator in stripped:
            basename = stripped.rsplit(separator, 1)[-1]
            if len(basename) >= _MIN_ANCHOR_CHARS:
                candidates.append(basename)
    for candidate in candidates:
        index = text.find(candidate)
        if index >= 0:
            logger.debug(
                f"Recovered preview anchor {candidate!r} for token {token!r} at {index}"
            )
            return candidate, index
    logger.debug(f"Could not recover a preview anchor for token {token!r}")
    return "", -1


def _preview_details(
    value: str, token: str, max_chars: int = MAX_ARGUMENT_PREVIEW_CHARS
) -> _ArgumentPreview:
    """Return a bounded window of *value* around *token*, with its offsets.

    Keeps the detected token in view when it occurs in a long command or file
    content string, so the user can tell whether it is a path or ordinary
    text.  Falls back to middle truncation when the token cannot be located,
    reporting ``-1`` offsets and line ``1`` so a UI can degrade to plain text.

    :param value: The full argument value.
    :param token: The detected path-like token within it.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The preview text and the token's position within it.
    """
    if max_chars <= 0:
        return _ArgumentPreview("", -1, -1, 0, 0, 1)
    text = value.strip()
    anchor = token
    index = text.find(token) if token else -1
    if token and index < 0:
        # The recorded token is normalised, so it is not always a literal
        # substring of the value (see _recover_anchor).  Anchor on a recovered
        # fragment rather than hiding the token in a middle truncation.
        anchor, index = _recover_anchor(text, token)
    line = text.count("\n", 0, index) + 1 if index >= 0 else 1
    if len(text) <= max_chars:
        if index < 0:
            return _ArgumentPreview(text, -1, -1, 0, 0, 1)
        return _ArgumentPreview(text, index, index + len(anchor), 0, 0, line)
    if index < 0:
        return _ArgumentPreview(truncate_middle(text, max_chars), -1, -1, 0, 0, 1)
    window = min(len(anchor), max_chars)
    before = (max_chars - window) // 2
    start = max(0, index - before)
    end = min(len(text), start + max_chars)
    prefix = "... " if start > 0 else ""
    suffix = " ..." if end < len(text) else ""
    token_start = len(prefix) + (index - start)
    return _ArgumentPreview(
        f"{prefix}{text[start:end]}{suffix}",
        token_start,
        token_start + min(len(anchor), end - index),
        start,
        len(text) - end,
        line,
    )


def _preview_context(
    value: str, token: str, max_chars: int = MAX_ARGUMENT_PREVIEW_CHARS
) -> str:
    """Return a bounded window of *value* around *token*.

    Thin wrapper over :func:`_preview_details` for callers that only need the
    preview text.

    :param value: The full argument value.
    :param token: The detected path-like token within it.
    :param max_chars: Maximum number of visible characters to keep.
    :returns: The bounded preview.
    """
    return _preview_details(value, token, max_chars).text


class PathRequest(BaseModel):
    """One path a tool call would touch that needs approval.

    :attr:`raw` is the string as discovered; :attr:`path` is its resolved
    location; :attr:`directory` is the directory to approve (the path itself
    when it is a directory, else its parent).  :attr:`confidence` and
    :attr:`source` describe how it was found, so the prompt can show a guessed
    path differently from a declared one.

    :attr:`kind` is ``outside`` (the path is outside the permitted roots) or
    ``sensitive`` (a credential-bearing file inside them).  ``outside`` is
    approved per directory, ``sensitive`` per file (:attr:`approval_key`).

    :attr:`argument_preview` is a bounded, token-centred preview of the full
    argument value, used by the approval UI.  :attr:`path` and
    :attr:`directory` remain full values for decisions and auditing; use the
    display helpers when rendering them.

    :attr:`covered_paths` lists every distinct resolved path that maps to this
    request's :attr:`approval_key` (all files in an approved directory, or the
    single sensitive file).  It lets the ask show what one session approval
    covers.

    :attr:`steps` lists the plan steps the requesting calls serve (empty
    when the run has no plan); it is display-only context for the ask and never
    affects a decision.

    :attr:`argument_length` is the length of the full argument value and
    :attr:`preview_token_start`/:attr:`preview_token_end` locate the matched
    token inside :attr:`argument_preview` (``-1`` when it cannot be located);
    :attr:`preview_omitted_before`/:attr:`preview_omitted_after` count value
    characters dropped at each side and :attr:`token_line` is the token's
    1-based line in the value.  Together they let a UI highlight the token and
    size the argument without re-parsing the preview or storing the full body.
    """

    tool: str
    argument: str
    raw: str
    path: str
    directory: str
    confidence: Confidence
    source: str
    kind: Literal["outside", "sensitive"] = "outside"
    argument_preview: str = ""
    argument_length: int = 0
    preview_token_start: int = -1
    preview_token_end: int = -1
    preview_omitted_before: int = 0
    preview_omitted_after: int = 0
    token_line: int = 1
    covered_paths: list[str] = Field(default_factory=list)
    steps: list[StepRef] = Field(default_factory=list)

    @property
    def approval_key(self) -> str:
        """Return the key a decision for this request is matched on.

        The resolved file for a ``sensitive`` request, the resolved directory
        for an ``outside`` one.
        """
        return self.path if self.kind == "sensitive" else self.directory

    def path_display(self) -> str:
        """Return a bounded display label for the resolved path."""
        return truncate_middle(self.path)

    def directory_display(self) -> str:
        """Return a bounded display label for the approval directory."""
        return truncate_middle(self.directory)

    def raw_preview(self) -> str:
        """Return a bounded display label for the discovered token."""
        return truncate_middle(self.raw, MAX_RAW_DISPLAY_CHARS)


def declared_checkpaths(tool_info: ToolInfo | None) -> list[str]:
    """Return the tool's declared path-argument names.

    Reads ``ToolInfo.checkpaths`` or the folded ``ToolInfo.meta['checkpaths']``
    (set by ``register_tools``); empty when the tool declares none.

    :param tool_info: Tool metadata, or ``None``.
    :returns: Declared path-argument names.
    """
    if tool_info is None:
        return []
    if tool_info.checkpaths:
        return list(tool_info.checkpaths)
    if tool_info.meta:
        folded = tool_info.meta.get("checkpaths")
        if isinstance(folded, list):
            return [str(name) for name in folded]
    return []


def _strip_file_uri(token: str) -> str | None:
    """Return the filesystem path of a ``file:`` URI, or ``None``.

    Only ``file:`` URIs name a local path; other schemes (``http``, ...) are
    network references.  A remote-host ``file://host/share`` URI is unusual on
    POSIX but its path component is still returned (conservatively checked).
    """
    if not token.lower().startswith("file:"):
        return None
    parsed = urlparse(token)
    path = unquote(parsed.path)
    return path or None


def _safe_expanduser(value: str | os.PathLike) -> Path | None:
    """Expand ``~`` without letting a missing home directory abort detection.

    ``Path.expanduser`` raises ``RuntimeError`` when the home directory cannot
    be determined.  Path discovery is advisory: a guessed token (for example a
    ``~nonsense`` fragment inside a code string) must be skipped, not crash the
    tool dispatch.

    :param value: The raw path-like value.
    :returns: The expanded path, or ``None`` when it cannot be expanded.
    """
    try:
        return Path(value).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug(f"Could not expand path {value!r}: {exc}; skipping")
        return None


def _safe_resolved(value: str | os.PathLike) -> Path | None:
    """Return a resolved path, or ``None`` when resolution fails.

    Used for the boundary itself and session approvals, where a crash would
    abort every tool call.

    :param value: The path to resolve.
    :returns: The resolved path, or ``None``.
    """
    path = _safe_expanduser(value)
    if path is None:
        return None
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug(f"Could not resolve path {value!r}: {exc}; skipping")
        return None


def _is_nonfile_url(token: str) -> bool:
    """Return whether a token is a URL other than a ``file:`` URI."""
    if "://" not in token:
        return False
    scheme = token.split("://", 1)[0].lower()
    return scheme != "file"


def _looks_pathlike(token: str, *, strict: bool = False) -> bool:
    """Return whether a cleaned shell/argument token looks like a path.

    With *strict* set only an anchored token counts: an absolute, ``~`` or
    ``./``/``../`` path, a ``file:`` URI, or a Windows drive path.  A bare
    fragment such as ``a/b`` inside prose is then not a path, so a file body
    is not mistaken for a shell command line.
    """
    if not token:
        return False
    if token.startswith("-"):
        # A flag; an ``--opt=value`` form is unwrapped before this call.
        return False
    if _is_nonfile_url(token):
        # A network URL, not a filesystem path (``file:`` URIs are unwrapped
        # before this call).
        return False
    if token[0] in "*?[":
        # A pure glob/regex fragment with no location.
        return False
    if token in (".", ".."):
        return False
    if token.startswith(("/", "~", "./", "../", "\\")):
        return True
    if strict:
        if _strip_file_uri(token) is not None:
            # A ``file:`` URI names a local path without an anchored prefix.
            return True
        # A drive-letter path (``C:/x`` or ``C:\\x``).
        return (
            len(token) >= 3
            and token[0].isalpha()
            and token[1] == ":"
            and token[2] in "/\\"
        )
    return "/" in token or "\\" in token


def _normalize_token(token: str) -> str:
    """Strip redirections, assignments and shell operators from a token."""
    # ``2>/tmp/x`` / ``>/tmp/x``: keep the part after the redirection.
    if ">" in token:
        token = token.rsplit(">", 1)[1]
    if "<" in token:
        token = token.rsplit("<", 1)[1]
    token = token.strip()
    # Unquoted shell operators are separate tokens (see split_shell_tokens),
    # but a quoted command substitution such as ``"$(wc -l < /tmp/x);"``
    # still carries its closing ``)`` and a trailing literal ``;``.
    token = token.removeprefix("$(")
    token = token.strip("(){}")
    while token and token[-1] in ";|&)":
        token = token[:-1]
    token = token.strip()
    if "=" in token:
        left, right = token.split("=", 1)
        # ``FOO=/etc`` env assignment or ``--out=/etc`` long option value.
        if left and left.lstrip("-").replace("_", "").isalnum():
            token = right
    return token


def platform_is_windows() -> bool:
    """Return whether arguments should be split with Windows quoting rules.

    Backslashes are literal path separators on Windows, so POSIX ``shlex``
    escape processing (``a\\ b``) must not be applied there.  Kept as a function
    so tests can pin either behaviour on any platform.

    :returns: ``True`` when running on Windows.
    """
    return os.name == "nt"


def split_arguments(text: str, *, windows: bool | None = None) -> list[str]:
    """Split *text* into shell-like argument tokens for the current platform.

    On POSIX this is :func:`shlex.split` unchanged: quotes group tokens,
    backslash escapes are honoured, and unbalanced quotes raise
    :class:`ValueError`.  On Windows the split is non-POSIX, so backslashes stay
    literal (``C:\\Users\\me\\a.txt`` is a single token); one enclosing quote
    pair is stripped from each token, and unbalanced quotes still raise
    :class:`ValueError`.

    :param text: The argument string to split.
    :param windows: Force Windows (``True``) or POSIX (``False``) rules;
        defaults to :func:`platform_is_windows`.
    :returns: The argument tokens.
    """
    if windows is None:
        windows = platform_is_windows()
    if not windows:
        return shlex.split(text)
    tokens = shlex.split(text, posix=False)
    stripped: list[str] = []
    for token in tokens:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        stripped.append(token)
    return stripped


def split_shell_tokens(text: str, *, windows: bool | None = None) -> list[str]:
    """Split a shell command into tokens, separating control operators.

    Unlike :func:`split_arguments` (used for ``/command`` arguments, where a
    ``;`` may be part of a value), this uses :mod:`shlex`'s punctuation mode so
    ``;``, ``|``, ``&``, ``<`` and ``>`` are separate tokens instead of
    clinging to a path.  Quotes still group a token, so a quoted path with
    spaces or shell characters stays intact.  Comments are disabled (as in
    :func:`shlex.split`): ``#`` is a literal character, not a comment marker.
    ``whitespace_split`` is enabled so ``=``, ``:`` and ``#`` do not split a
    token; only whitespace and the punctuation characters do.

    :param text: The shell command string.
    :param windows: Force Windows (``True``) or POSIX (``False``) rules;
        defaults to :func:`platform_is_windows`.
    :returns: The argument and operator tokens.
    """
    if windows is None:
        windows = platform_is_windows()
    lexer = shlex.shlex(
        text,
        posix=not windows,
        punctuation_chars="();<>|&",
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    if windows:
        stripped: list[str] = []
        for token in tokens:
            if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
                token = token[1:-1]
            stripped.append(token)
        return stripped
    return tokens


def _tokens_for_value(value: str, *, command_like: bool = True) -> list[str]:
    """Split a string value into candidate tokens.

    A whitespace-containing value is treated as a shell command string and
    split with :func:`split_shell_tokens` (falling back to ``str.split`` on a
    quoting error); a single-token value (a plain path) is returned as-is.
    Windows quoting keeps backslash separators literal.

    When *command_like* is ``False`` the value is not a shell command (a file
    body, a note), so it is returned whole and never chopped into pseudo
    tokens.
    """
    text = value.strip()
    if not text:
        return []
    if not command_like:
        return [text]
    if not any(ch.isspace() for ch in text):
        return [text]
    try:
        return split_shell_tokens(text)
    except ValueError:
        logger.debug("Could not split value; falling back to whitespace")
        return text.split()


def _resolve_against(text: str, root: Path) -> Path | None:
    """Resolve *text* against *root* (for relative inputs), or ``None``.

    Non-strict: the target need not exist.  A ``file:`` URI is unwrapped to
    its filesystem path first; a symlink loop is returned as ``None`` so it is
    not turned into a misleading approval request.
    """
    if not text.strip():
        return None
    try:
        text = _strip_file_uri(text) or text
        candidate = _safe_expanduser(text)
        if candidate is None:
            return None
        if not is_absolute_path(candidate):
            candidate = root / candidate
        elif not candidate.drive and Path(root.anchor).drive:
            # Windows: a drive-less rooted token (``/``, ``/etc/x``) borrows the
            # process working directory's drive in resolve(); anchor it to the
            # project root's drive (the session boundary) instead.
            candidate = Path(root.anchor) / candidate.relative_to(candidate.anchor)
        return candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug(f"Could not resolve guessed path {text!r}: {exc}; skipping")
        return None


def detect_path_requests(
    tool: str,
    arguments: Mapping[str, Any],
    tool_info: ToolInfo | None = None,
    *,
    project_root: str | os.PathLike | None = None,
    allowed_dirs: Sequence[str] | None = None,
    allowed_files: Sequence[str] | None = None,
    picker_paths: Sequence[str] | None = None,
    include_sensitive: bool = False,
    path_check_mode: PathCheckMode = DEFAULT_PATH_CHECK_MODE,
) -> list[PathRequest]:
    """Return the paths a tool call would touch that need approval.

    Layered discovery (see the module docstring) unions declared
    ``checkpaths`` values, picker-declared paths, and heuristics.  Two rounds
    become requests: paths outside the permitted roots (``kind="outside"``,
    approved per directory) and, when *include_sensitive* is set, sensitive
    files inside them (``kind="sensitive"``, approved per file).  Requests are
    de-duplicated by :attr:`PathRequest.approval_key`, keeping the strongest
    confidence tier.

    :param tool: Tool name (recorded on each request).
    :param arguments: The arguments the call would pass.
    :param tool_info: Tool metadata (for ``checkpaths``), or ``None``.
    :param project_root: Boundary directory; defaults to the current directory.
    :param allowed_dirs: Additional permitted directories (session approvals).
    :param allowed_files: Sensitive files already approved for the session.
    :param picker_paths: Paths the picker declared for this call, or ``None``.
    :param include_sensitive: Also request sensitive files inside the roots
        (the permission second round).
    :returns: Approval requests, sorted by approval key.
    """
    logger.debug(f"{path_check_mode = }")
    if path_check_mode == "off":
        return []
    logger.debug(
        f"Detecting path requests\n{tool = }\n{arguments = }\n"
        f"{project_root = }\n{allowed_dirs = }\n{allowed_files = }\n"
        f"{picker_paths = }\n{include_sensitive = }"
    )
    root = _safe_resolved(project_root) if project_root else Path.cwd().resolve()
    if root is None:
        logger.warning("Could not resolve project root; using the current directory")
        root = Path.cwd().resolve()
    roots = permitted_roots(project_root, allowed_dirs)
    approved_files = {
        str(resolved)
        for entry in (allowed_files or [])
        if str(entry).strip() and (resolved := _safe_resolved(entry)) is not None
    }
    requests: dict[str, PathRequest] = {}

    def consider(
        raw: Any,
        argument: str,
        confidence: Confidence,
        source: str,
        *,
        argument_value: str,
    ) -> None:
        resolved = _resolve_against(str(raw), root)
        if resolved is None:
            return
        if path_is_allowed(resolved, roots):
            # Inside a permitted root: only a sensitive file needs approval,
            # and not when it was already approved for the session.
            if (
                not include_sensitive
                or not is_sensitive(resolved)
                or str(resolved) in approved_files
            ):
                return
            kind: Literal["outside", "sensitive"] = "sensitive"
            key = str(resolved)
            directory = resolved.parent
        else:
            kind = "outside"
            directory = resolved if resolved.is_dir() else resolved.parent
            key = str(directory)
        path_str = str(resolved)
        if key in requests:
            # A stronger tier (encountered first) already covers this directory;
            # keep every distinct path so the ask can show its coverage.
            existing = requests[key]
            if path_str not in existing.covered_paths:
                existing.covered_paths.append(path_str)
            return
        argument_text = str(argument_value)
        preview = _preview_details(argument_text, str(raw))
        requests[key] = PathRequest(
            tool=tool,
            argument=argument,
            raw=os.path.normpath(str(raw)),
            path=os.path.normpath(str(resolved)),
            directory=str(directory),
            confidence=confidence,
            source=source,
            kind=kind,
            argument_preview=preview.text,
            argument_length=len(argument_text),
            preview_token_start=preview.token_start,
            preview_token_end=preview.token_end,
            preview_omitted_before=preview.omitted_before,
            preview_omitted_after=preview.omitted_after,
            token_line=preview.token_line,
            covered_paths=[path_str],
        )

    declared = declared_checkpaths(tool_info)
    declared_values = {name.lower() for name in declared}

    # 1. Declared checkpaths: the authoritative, deterministic tier.
    for name in declared:
        value = arguments.get(name)
        if isinstance(value, (str, os.PathLike)):
            consider(
                value,
                name,
                "declared",
                f"checkpaths:{name}",
                argument_value=str(value),
            )

    # 2. Paths the picker declared for the call.
    for raw in picker_paths or []:
        if isinstance(raw, str) and raw.strip():
            consider(
                raw,
                "paths",
                "expected",
                "picker",
                argument_value=raw,
            )

    if path_check_mode == "declared":
        return list(requests.values())

    # 3. Argument names that look path-ish.
    for name, value in arguments.items():
        if name.lower() in declared_values or not isinstance(value, str):
            continue
        if is_path_argument_name(name):
            consider(
                value,
                name,
                "guess",
                f"name:{name}",
                argument_value=value,
            )

    # 4. Path-like values, including tokens of shell command strings.  A bare
    #    sensitive filename (``cat .env``) is not path-like but is considered.
    #    Only anchored tokens count, and only a command-like argument is shell
    #    split: a file body or a note is prose, not a command line.
    for name, value in arguments.items():
        if not isinstance(value, str):
            continue
        command_like = is_command_argument_name(name)
        multi_line = "\n" in value
        oversized = len(value) > MAX_VALUE_SCAN_CHARS
        if not command_like and (multi_line or oversized):
            logger.debug(
                f"Skipping value scan for {name!r}\n{len(value) = }\n"
                f"{multi_line = }\n{oversized = }"
            )
            continue
        for token in _tokens_for_value(value, command_like=command_like):
            candidate = _normalize_token(token)
            if _looks_pathlike(candidate, strict=True) or (
                include_sensitive and is_sensitive(candidate)
            ):
                consider(
                    candidate,
                    name,
                    "guess",
                    f"value:{name}",
                    argument_value=value,
                )

    logger.debug(f"Detected path requests\n{len(requests) = }\n{list(requests) = }")
    return sorted(requests.values(), key=lambda request: request.approval_key)


def _resolve_relative_value(value: str, root: Path) -> str | None:
    """Return the absolute form of a single relative path *value*, or ``None``.

    ``None`` means "leave the value as-is": empty, a URL (non-``file:``),
    a ``file:`` URI, a flag, a glob fragment, or already absolute.  A ``file:``
    URI is left untouched because it is not a bare filesystem path argument.
    """
    if not value.strip():
        return None
    text = value.strip()
    if _strip_file_uri(text) is not None or _is_nonfile_url(text):
        return None
    if text.startswith("-") or text[0] in "*?[":
        return None
    try:
        candidate = _safe_expanduser(text)
        if candidate is None:
            return None
        if is_absolute_path(candidate):
            return None
        return str((root / candidate).resolve())
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug(f"Could not resolve path value {text!r}: {exc}; leaving as-is")
        return None


def resolve_path_arguments(
    arguments: Mapping[str, Any],
    tool_info: ToolInfo | None,
    *,
    project_root: str | os.PathLike | None = None,
) -> dict[str, Any]:
    """Return *arguments* with relative filesystem paths made absolute.

    The tools run in the MCP subprocess, whose working directory is fixed at
    spawn, so a per-session project root cannot reach them via ``chdir``.
    Resolving relative path arguments to absolute against the session root here
    lets any local tool operate under the root regardless of its own cwd, and
    works for third-party tools too (it does not depend on the tool being
    Klea-authored).

    Rules:

    * a declared ``checkpaths`` argument is always resolved (string or
      ``list[str]`` value);
    * other arguments are resolved heuristically when the argument **name** is
      path-ish (:func:`klea_utils.tool_args.is_path_argument_name`) and the
      value is a **single-token**, non-URL/non-flag/non-glob string
      (multi-token shell command strings are never rewritten);
    * ``working_directory`` (the ``run_command`` convention) defaults to the
      session root when unset;
    * absolute paths and URLs are left unchanged.

    :param arguments: The call's bound arguments.
    :param tool_info: The tool's metadata (for ``checkpaths``), or ``None``.
    :param project_root: Session root; defaults to the process working
        directory.
    :returns: A copy of *arguments* with relative path values made absolute.
    """
    if not arguments:
        return dict(arguments)
    root = (
        Path(project_root).expanduser().resolve()
        if project_root
        else Path.cwd().resolve()
    )
    declared = {name.lower() for name in declared_checkpaths(tool_info)}
    result = dict(arguments)
    for name, value in arguments.items():
        name_lower = name.lower()
        is_declared = name_lower in declared
        # ``run_command`` runs in the project root when no directory is given.
        if name_lower == "working_directory" and not value:
            result[name] = str(root)
            continue
        if isinstance(value, list):
            if not is_declared:
                continue
            resolved_items = [
                _resolve_relative_value(item, root) or item
                for item in value
                if isinstance(item, str)
            ]
            if len(resolved_items) == len(value):
                result[name] = resolved_items
            continue
        if not isinstance(value, str) or not value.strip():
            continue
        heuristic = is_path_argument_name(name) and not any(
            ch.isspace() for ch in value.strip()
        )
        if not (is_declared or heuristic):
            continue
        resolved = _resolve_relative_value(value, root)
        if resolved is not None:
            result[name] = resolved
    # ``run_command``'s working directory may be omitted entirely; default it to
    # the session root when the tool declares it.
    if "working_directory" in declared:
        key = next(
            (name for name in arguments if name.lower() == "working_directory"),
            "working_directory",
        )
        if not result.get(key):
            result[key] = str(root)
    logger.debug(f"Resolved path arguments\n{arguments = }\n{result = }\n{root = }")
    return result
