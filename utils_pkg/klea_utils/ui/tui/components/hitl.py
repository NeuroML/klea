#!/usr/bin/env python3
"""
HITL review/input/permission panels for the Klea TUI (ADR-0046).

When a run pauses at an interrupt, the app mounts an inline panel in the chat
panel rather than a modal, so the transcript stays scrollable while the user
reads the ask and decides.  A ``review`` ask offers Continue / Revise with
feedback / Cancel; an ``input`` ask offers one field per question plus Answer /
Cancel; a
``permission`` ask offers once/session/not-a-path/deny per requested path
(ADR-0007).

Each panel posts :class:`HitlDecisionPanel.Decided` (carrying a
:class:`HitlDecision`) instead of dismissing; the app removes the panel and
resumes the same run.

File: klea_utils/ui/tui/components/hitl.py

Copyright 2026 Ankur Sinha
Author: Ankur Sinha <sanjay DOT ankur AT gmail dot com>
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, ClassVar

from rich.text import Text
from textual import on
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import (
    Button,
    Collapsible,
    Input,
    RadioButton,
    RadioSet,
    Rule,
    TextArea,
)

from klea_utils.ui.tui.components.buttons import action_button
from klea_utils.ui.tui.components.input import QueryTextArea
from klea_utils.ui.tui.components.selectable import SelectableStatic

logger = logging.getLogger(__name__)

#: Path-permission decision options and their labels.  "Not a path" is offered
#: only for a ``guess``-tier request (see :meth:`PermissionPanel._options`).
_PERMISSION_OPTION_LABELS = {
    "once": "Once",
    "session": "Session",
    "not_a_path": "Not a path",
    "deny": "Deny",
}

#: Cap for one plan-step summary line in the permission ask (display only).
MAX_PERMISSION_STEP_SUMMARY_CHARS = 160
#: Cap for the number of step lines the permission ask renders.
MAX_PERMISSION_STEP_LINES = 8


@dataclass(frozen=True)
class HitlDecision:
    """The user's answer to a HITL ask.

    :param response: The resume mapping sent to the server, or ``None`` on a
        cancel.
    :param cancel: Whether the user cancelled the interrupt instead of
        answering.
    """

    response: dict[str, Any] | None
    cancel: bool = False


class HitlDecisionPanel(Vertical):
    """Base for the inline HITL panels.

    A panel owns its form and posts :class:`Decided` when the user answers; the
    app removes it and resumes the run.  It is a sibling of the transcript (not
    a modal), so the chat stays scrollable while the ask is open.  It is
    bounded (``max-height``); only the prompt text scrolls, inside the inner
    ``.hitl-text`` region, while the action buttons stay pinned in the
    ``.hitl-footer`` row so a long plan/digest cannot hide them.
    """

    BINDINGS: ClassVar[list[Binding]] = [Binding("escape", "cancel", "Cancel")]

    DEFAULT_CSS = """
    HitlDecisionPanel {
        height: 2fr;
        max-height: 90%;
        overflow: hidden;
        border: round $primary;
        padding: 0 2;
        background: $surface;
    }
    HitlDecisionPanel #hitl-title,
    HitlDecisionPanel #perm-title {
        text-style: bold;
        height: 1;
    }
    HitlDecisionPanel #hitl-headline {
        text-style: bold;
        height: auto;
    }
    HitlDecisionPanel #hitl-question {
        color: $text-muted;
        text-style: bold;
        height: auto;
    }
    HitlDecisionPanel .hitl-section {
        height: auto;
        margin-top: 2;
    }
    HitlDecisionPanel .hitl-section-title {
        text-style: bold;
        color: $text-muted;
        height: auto;
        margin-top: 0;
        padding-top: 1;
    }
    HitlDecisionPanel .hitl-section-body {
        height: auto;
        padding-top: 1;
        padding-left: 2;
        margin-bottom: 1;
        border-left: outer $primary 30%;
    }
    HitlDecisionPanel Input {
        width: 1fr;
        margin-top: 1;
        border: tall $primary 40%;
        background: $primary 15%;
    }
    HitlDecisionPanel QueryTextArea {
        width: 1fr;
        height: auto;
        max-height: 8;
        border: tall $primary 40%;
        background: $primary 15%;
        margin-top: 1;
        /* Keep the buttons below the field from sitting flush against it. */
        margin-bottom: 1;
    }
    HitlDecisionPanel Input:focus,
    HitlDecisionPanel QueryTextArea:focus {
        border: tall $primary;
    }
    HitlDecisionPanel RadioSet {
        margin-top: 1;
    }
    HitlDecisionPanel .hitl-hint {
        color: $text-muted;
        height: auto;
    }
    HitlDecisionPanel .hitl-question-divider {
        margin: 1 0;
    }
    HitlDecisionPanel .perm-request {
        height: auto;
        margin-top: 1;
    }
    HitlDecisionPanel .hitl-text {
        height: 1fr;
        max-height: 100%;
        overflow-y: auto;
    }
    HitlDecisionPanel .hitl-footer {
        height: auto;
    }
    HitlDecisionPanel.hitl-review-bar {
        height: auto;
        max-height: 100%;
    }
    """

    class Decided(Message):
        """Posted when the user answers an ask.

        :param decision: The user's :class:`HitlDecision`.
        """

        def __init__(self, decision: HitlDecision) -> None:
            self.decision = decision
            super().__init__()

    def action_cancel(self) -> None:
        """Cancel the ask (Escape or the Cancel button)."""
        self.post_message(self.Decided(HitlDecision(None, cancel=True)))


class HitlPanel(HitlDecisionPanel):
    """An inline review / input ask.

    A ``review`` ask renders the headline and sections (the plan/digest) with a
    continue / revise-with-feedback / cancel row; an ``input`` ask renders one
    field per question with an answer / cancel row.
    """

    def __init__(self, ask: dict[str, Any]) -> None:
        """Build the panel for the interrupt *ask*.

        :param ask: The interrupt ``data`` (``kind``, ``question``/
            ``questions``, ``headline``/``sections``).
        """
        super().__init__()
        self.ask = ask
        self._questions: list[dict[str, Any]] = []
        if ask.get("kind", "input") == "review":
            # A review ask is a footer-only action bar: the plan it asks about
            # now lives in the transcript, so the panel must not claim the tall
            # body height the input and permission forms still use.
            self.add_class("hitl-review-bar")

    def compose(self) -> ComposeResult:
        """Compose the review action bar or the input form.

        A review ask renders only its label and the pinned action bar: the
        plan or digest it is asking about lives in the transcript as ordinary
        collapsible blocks, so the panel itself carries no body to scroll.  An
        input ask keeps its prompt text and answer fields in the scrolling
        ``.hitl-text`` region, with only its action buttons in the pinned
        ``.hitl-footer`` row so a long ask cannot push them off screen.
        """
        kind = self.ask.get("kind", "input")
        if kind == "review":
            yield SelectableStatic("Plan review", id="hitl-title")
            with Vertical(classes="hitl-footer"):
                yield from self._compose_review_controls()
            return
        with VerticalScroll(id="hitl-text", classes="hitl-text"):
            yield SelectableStatic("User input", id="hitl-title")
            yield from self._compose_input_text()
        with Vertical(classes="hitl-footer"):
            yield from self._compose_input_controls()

    def _compose_sections(self) -> ComposeResult:
        """Compose optional ask sections (a review's plan/progress content).

        Only review asks carry sections.  Each section is rendered inside a
        :class:`~textual.widgets.Collapsible` so a multi-section ask (for
        example several candidate plans) can be reviewed one entry at a time.
        The payload title is shown verbatim (falling back to ``Details`` when
        it is empty) and only the first section starts expanded, so the first
        entry opens while the rest stay collapsed until the user expands them.
        """
        sections = [
            section
            for section in (self.ask.get("sections") or [])
            if isinstance(section, Mapping)
        ]
        single = len(sections) == 1
        for index, section in enumerate(sections):
            title = str(section.get("title") or "").strip() or "Details"
            if single:
                yield SelectableStatic(
                    title,
                    id=f"hitl-section-{index}-title",
                    classes="hitl-section-title",
                    markup=False,
                )
                yield SelectableStatic(
                    str(section.get("body", "")),
                    id=f"hitl-section-{index}-body",
                    classes="hitl-section-body",
                    markup=False,
                )
                continue
            with Collapsible(
                title=title,
                collapsed=index > 0,
                id=f"hitl-section-{index}",
                classes="hitl-section",
            ):
                yield SelectableStatic(
                    str(section.get("body", "")),
                    id=f"hitl-section-{index}-body",
                    classes="hitl-section-body",
                    markup=False,
                )

    def _compose_review_controls(self) -> ComposeResult:
        """Compose the review's feedback field and action buttons."""
        yield QueryTextArea(
            id="hitl-feedback",
            submit_on_enter=False,
            placeholder="Feedback (required to revise)",
        )
        with Horizontal(classes="actions"):
            yield action_button(
                "Continue", id="hitl-approve", variant="primary", compact=True
            )
            yield action_button("Revise with feedback", id="hitl-revise", compact=True)
            yield action_button(
                "Cancel", id="hitl-cancel", variant="default", compact=True
            )

    def _compose_input_text(self) -> ComposeResult:
        """Compose the input ask's prompt text (sections and questions).

        Each answer field is emitted directly under its own question, so it
        stays inside the scrolling payload and moves with that question.
        """
        yield from self._compose_sections()
        questions = self.ask.get("questions")
        if not isinstance(questions, list) or not questions:
            fallback = self.ask.get("question") or "More information is needed."
            questions = [{"question": fallback}]
        self._questions = [q for q in questions if isinstance(q, dict)]
        for index, question in enumerate(self._questions):
            # Separate consecutive question sets with a rule, mirroring the
            # permission panel; the first set needs no divider above it.
            if index:
                yield Rule(classes="hitl-question-divider")
            yield SelectableStatic(str(question.get("question", "")))
            # The answer field sits inside the scrolling payload directly under
            # its question; only the action buttons stay pinned in the footer.
            yield Input(id=f"hitl-answer-{index}")

    def _compose_input_controls(self) -> ComposeResult:
        """Compose the input ask's action buttons (the fields live with their questions)."""
        with Horizontal(classes="actions"):
            yield action_button(
                "Answer", id="hitl-answer", variant="primary", compact=True
            )
            yield action_button(
                "Cancel", id="hitl-cancel", variant="default", compact=True
            )

    def on_mount(self) -> None:
        """Focus the first field and gate Revise on the initial feedback text."""
        fields = list(self.query(Input)) or list(self.query(QueryTextArea))
        if fields:
            fields[0].focus()
        # A review ask's Revise button is inert until the feedback field holds
        # non-blank text: the dimmed disabled state is the "feedback required"
        # cue (the field's placeholder repeats it), so no always-present hint
        # row has to reserve space between the field and the buttons.
        for button in self.query("#hitl-revise"):
            button.disabled = True

    @on(TextArea.Changed)
    def on_feedback_changed(self, event: TextArea.Changed) -> None:
        """Toggle Revise as the review feedback field is filled or emptied.

        :param event: The ``TextArea.Changed`` event.
        """
        if event.text_area.id != "hitl-feedback":
            return
        feedback = event.text_area.text or ""
        for button in self.query("#hitl-revise"):
            button.disabled = not feedback.strip()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Post the decision for the pressed button.

        :param event: The ``Button.Pressed`` event.
        """
        button_id = event.button.id
        if button_id == "hitl-approve":
            self.post_message(self.Decided(HitlDecision({"decision": "approve"})))
        elif button_id == "hitl-revise":
            field = self.query_one("#hitl-feedback", QueryTextArea)
            feedback = field.text or ""
            if not feedback.strip():
                # Safety net: the disabled button normally cannot be pressed.
                field.focus()
                return
            self.post_message(
                self.Decided(HitlDecision({"decision": "revise", "feedback": feedback}))
            )
        elif button_id == "hitl-answer":
            answers = [
                self.query_one(f"#hitl-answer-{index}", Input).value or ""
                for index in range(len(self._questions))
            ]
            self.post_message(self.Decided(HitlDecision({"answers": answers})))
        elif button_id == "hitl-cancel":
            self.action_cancel()


def _permission_key(request: Mapping[str, Any]) -> str:
    """Return the approval key for a path request (ADR-0007).

    The resolved file for a ``sensitive`` request, the resolved directory for an
    ``outside`` one.

    :param request: A permission request dict.
    :returns: The key the decision is recorded against.
    """
    if request.get("kind") == "sensitive":
        return str(request.get("path", ""))
    return str(request.get("directory", ""))


def _permission_path_display(request: Mapping[str, Any]) -> str:
    """Return the bounded target path for a permission request."""
    return str(
        request.get("path_display")
        or request.get("path")
        or request.get("directory", "")
    )


def _permission_directory_display(request: Mapping[str, Any]) -> str:
    """Return the bounded approval directory for a permission request."""
    return str(request.get("directory_display") or request.get("directory", ""))


class _HintText(Text):
    """A Rich :class:`~rich.text.Text` that also answers plain-string checks.

    The path-check helpers return styled text so every key label is bold,
    while ``in``/``==`` against the plain string keeps the plain-text
    contract callers and tests rely on.
    """

    def __contains__(self, other: object) -> bool:
        if isinstance(other, str):
            return other in self.plain
        if isinstance(other, Text):
            return other.plain in self.plain
        return False

    def __eq__(self, other: object) -> bool:
        if isinstance(other, str):
            return self.plain == other
        return super().__eq__(other)


def _permission_scope(request: Mapping[str, Any]) -> Text | str:
    """Return the session-approval scope when it differs from the target path."""
    path = str(request.get("path", ""))
    directory = str(request.get("directory", ""))
    if request.get("kind") != "sensitive" and path and directory and path != directory:
        scope = _HintText()
        scope.append("Session approval covers: ", style="bold")
        scope.append(_permission_directory_display(request))
        return scope
    return ""


class PermissionPanel(HitlDecisionPanel):
    """An inline ask collecting a once/session/deny decision per requested path.

    Each request (a sensitive file or an outside-project path, ADR-0007)
    gets a :class:`~textual.widgets.RadioSet` defaulting to ``deny``; Submit
    posts the per-key decisions, Cancel (or Escape) cancels the ask.
    """

    def __init__(self, ask: dict[str, Any]) -> None:
        """Build the panel for the permission interrupt *ask*.

        :param ask: The interrupt ``data`` (``requests``, ``question``).
        """
        super().__init__()
        self.ask = ask

    def _requests(self) -> list[Mapping[str, Any]]:
        """Return the ask's path requests (a fallback when the list is empty)."""
        requests = self.ask.get("requests")
        if not isinstance(requests, list) or not requests:
            requests = [{"kind": "outside", "path": self.ask.get("question", "")}]
        return [request for request in requests if isinstance(request, Mapping)]

    @staticmethod
    def _title(request: Mapping[str, Any]) -> str:
        """Return the row title for a request."""
        path = _permission_path_display(request)
        if request.get("kind") == "sensitive":
            return f"Sensitive file: {path}"
        return f"Outside project path: {path}"

    @staticmethod
    def _hint(request: Mapping[str, Any]) -> str:
        """Return the tool-call context (tool, argument, value, confidence)."""
        tool = str(request.get("tool", ""))
        argument = str(request.get("argument", ""))
        confidence = str(request.get("confidence", ""))
        value = str(request.get("argument_preview") or request.get("raw", ""))
        raw = str(request.get("raw_preview") or request.get("raw", ""))
        source = str(request.get("source", ""))
        detail = (
            f"{tool}: {argument} = {value} ({confidence})" if tool or argument else ""
        )
        if raw and (source.startswith("value:") or raw not in value):
            detail = (
                f"{detail}\nDetected token: {raw}"
                if detail
                else f"Detected token: {raw}"
            )
        if source:
            detail = f"{detail}\nSource: {source}" if detail else f"Source: {source}"
        if request.get("kind") == "sensitive":
            note = "Commonly holds credentials."
            return f"{detail} - {note}" if detail else note
        return detail

    @classmethod
    def _hint_text(cls, request: Mapping[str, Any]) -> Text:
        """Return :meth:`_hint` as styled text with its key labels bold.

        Same lines and values as the plain :meth:`_hint` so a request without
        preview offsets (an older checkpoint) still renders with every key
        label bold instead of an unstyled string.

        :param request: A permission request dict.
        :returns: A styled ``Text`` carrying the plain hint's content.
        """
        tool = str(request.get("tool", ""))
        argument = str(request.get("argument", ""))
        confidence = str(request.get("confidence", ""))
        value = str(request.get("argument_preview") or request.get("raw", ""))
        raw = str(request.get("raw_preview") or request.get("raw", ""))
        source = str(request.get("source", ""))
        text = _HintText()
        if tool or argument:
            text.append(tool, style="bold")
            text.append(": ")
            text.append(argument, style="bold")
            text.append(f" = {value} ({confidence})")
        if raw and (source.startswith("value:") or raw not in value):
            if text.plain:
                text.append("\n")
            text.append("Detected token: ", style="bold")
            text.append(raw)
        if source:
            if text.plain:
                text.append("\n")
            text.append("Source: ", style="bold")
            text.append(source)
        if request.get("kind") == "sensitive":
            note = "Commonly holds credentials."
            if text.plain:
                text.append(" - ")
            text.append(note)
        return text

    @classmethod
    def _hint_renderable(cls, request: Mapping[str, Any]) -> Text:
        """Return the tool-call context as a styled :class:`rich.text.Text`.

        Keeps :meth:`_hint`'s plain-string contract for the fallback while
        offering a richer renderable for the panel: the tool and argument, an
        explicit detected path with its confidence reason, and a ``Context:``
        block whose detected token is highlighted (reverse video) with
        :meth:`rich.text.Text.stylize` at the request's
        ``preview_token_start``/``preview_token_end`` offsets, followed by an
        omission/line note.  A request that carries no token offsets (an older
        checkpoint) falls back to :meth:`_hint_text`, the same hint with its
        key labels bold, so the panel still renders and reads alike.

        :param request: A permission request dict.
        :returns: A styled ``Text`` whose key labels are bold.
        """
        token_start = request.get("preview_token_start", -1)
        token_end = request.get("preview_token_end", -1)
        if not isinstance(token_start, int) or token_start < 0:
            return cls._hint_text(request)

        tool = str(request.get("tool", ""))
        argument = str(request.get("argument", ""))
        confidence = str(request.get("confidence", ""))
        reason = str(request.get("confidence_reason") or confidence)
        raw = str(request.get("raw_preview") or request.get("raw", ""))
        preview = str(request.get("argument_preview", ""))
        token_line = request.get("token_line", 1)
        if not isinstance(token_line, int) or token_line < 1:
            token_line = 1
        omitted_before = request.get("preview_omitted_before", 0)
        omitted_after = request.get("preview_omitted_after", 0)
        omitted = (omitted_before if isinstance(omitted_before, int) else 0) + (
            omitted_after if isinstance(omitted_after, int) else 0
        )
        total_lines = preview.count("\n") + 1

        logger.debug(
            f"Rendering permission hint\n{tool = }\n{argument = }\n"
            f"{token_start = }\n{token_end = }\n{reason = }"
        )

        text = _HintText()
        if tool:
            text.append("Tool: ", style="bold")
            text.append(f"{tool}\n")
        if argument:
            text.append("Argument: ", style="bold")
            text.append(f"{argument}\n")
        if raw:
            text.append("Detected path: ", style="bold")
            text.append(f"{raw} ({reason})\n")
        context = Text(preview)
        if isinstance(token_end, int) and token_end > token_start:
            context.stylize("reverse", token_start, min(token_end, len(preview)))
        text.append("Context: ", style="bold")
        text.append_text(context)
        text.append(
            f" ({omitted} chars omitted before/after, line {token_line} of {total_lines})"
        )
        return text

    @staticmethod
    def _coverage(request: Mapping[str, Any]) -> Text | str:
        """Return the paths covered by this request's session approval."""
        paths = (
            request.get("covered_paths_display") or request.get("covered_paths") or []
        )
        if not isinstance(paths, list) or len(paths) < 2:
            return ""
        coverage = _HintText()
        coverage.append("Covers:", style="bold")
        for path in paths:
            coverage.append(f"\n- {path}")
        return coverage

    @staticmethod
    def _options(request: Mapping[str, Any]) -> tuple[str, ...]:
        """Return the decision options for a request (``RadioSet`` order).

        "Not a path" is offered only for a ``guess``-tier request, where the
        gate may have mistaken a non-path value for a path.
        """
        options = ["once", "session"]
        if request.get("confidence") == "guess":
            options.append("not_a_path")
        options.append("deny")
        return tuple(options)

    @classmethod
    def _step_lines(cls, ask: Mapping[str, Any]) -> list[str]:
        """Return bounded ``Step N: summary`` lines for the permission ask.

        The ask carries display-only plan-step context (``steps``) so the user
        can see what work each requested path is wanted for (ADR-0007).  Each
        entry is rendered as a single, whitespace-collapsed line; a summary
        longer than :data:`MAX_PERMISSION_STEP_SUMMARY_CHARS` is cut at the end
        with an ASCII ``...``.  The list is capped at
        :data:`MAX_PERMISSION_STEP_LINES`, so a pathological payload cannot
        flood the panel.  An ask without step context (an older checkpoint, or
        a plan-less run such as Klea RAG) yields an empty list, so nothing is
        rendered and the panel is unchanged.

        :param ask: The permission interrupt payload.
        :returns: The bounded step lines, in the payload's order.
        """
        steps = ask.get("steps")
        if not isinstance(steps, list):
            return []
        lines: list[str] = []
        for step in steps[:MAX_PERMISSION_STEP_LINES]:
            if not isinstance(step, Mapping):
                continue
            number = step.get("step_number")
            summary = " ".join(str(step.get("summary") or "").split())
            if not summary:
                continue
            if len(summary) > MAX_PERMISSION_STEP_SUMMARY_CHARS:
                summary = summary[:MAX_PERMISSION_STEP_SUMMARY_CHARS].rstrip() + "..."
            lines.append(f"Step {number}: {summary}" if number is not None else summary)
        return lines

    #: Heading for requests that carry no plan-step context (grouped layout).
    OTHER_HEADING = "Other paths"

    #: Cap for the number of display lines one plan-step heading may take.
    STEP_HEADING_MAX_LINES = 2

    #: Width a plan-step heading wraps at: the panel's inner width at 80 cols.
    STEP_HEADING_WRAP_CHARS = 76

    @staticmethod
    def _request_steps(request: Mapping[str, Any]) -> list[int]:
        """Return the plan-step numbers a request serves, sorted.

        :param request: One serialized permission request.
        :returns: The step numbers, ascending; empty when it carries none.
        """
        steps = request.get("steps")
        if not isinstance(steps, list):
            return []
        numbers: list[int] = []
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            number = step.get("step_number")
            if isinstance(number, int) and number not in numbers:
                numbers.append(number)
        return sorted(numbers)

    @classmethod
    def _step_heading(cls, number: int, summary: str) -> str:
        """Return one bounded ``Step N: summary`` heading line (display only).

        It is whitespace-collapsed and cut to
        :data:`MAX_PERMISSION_STEP_SUMMARY_CHARS` with an ASCII ``...``, like
        :meth:`_step_lines`.

        :param number: The plan step number.
        :param summary: The step summary, possibly empty.
        :returns: The heading line.
        """
        text = " ".join(summary.split())
        if len(text) > MAX_PERMISSION_STEP_SUMMARY_CHARS:
            text = text[:MAX_PERMISSION_STEP_SUMMARY_CHARS].rstrip() + "..."
        return f"Step {number}: {text}" if text else f"Step {number}"

    @classmethod
    def _step_static(cls, line: str, coverage: str = "") -> SelectableStatic:
        """Return one plan-step heading line, set apart and bold.

        The heading sets its plan step off from the request blocks around it
        (ADR-0007): a blank line above it and the ``Step N: summary`` text in
        bold.  The emphasis comes from a bold Rich ``Text`` rather than Rich
        markup, so the model-authored summary is still never parsed as markup;
        the blank line rides on the same renderable, so no extra widget is
        inserted and the rest of the panel is unchanged.  A long summary wraps
        onto at most :attr:`STEP_HEADING_MAX_LINES` lines and ends in an ASCII
        ``...`` when it is cut.  Optional *coverage* text (the group's path
        counts) is appended below the heading as one muted line, still on the
        same markup-free renderable.

        :param line: The bounded ``Step N: summary`` (or heading) line.
        :param coverage: The muted coverage line, or ``""`` for none.
        :returns: The heading widget.
        """
        text = Text("\n")
        heading = Text(cls._wrap_heading(line))
        heading.stylize("bold")
        text.append_text(heading)
        if coverage:
            text.append("\n")
            note = Text(coverage)
            note.stylize("dim")
            text.append_text(note)
        return SelectableStatic(text, markup=False)

    @classmethod
    def _wrap_heading(cls, line: str) -> str:
        """Return *line* wrapped to :attr:`STEP_HEADING_WRAP_CHARS` and capped.

        The wrap breaks on spaces, keeps at most
        :attr:`STEP_HEADING_MAX_LINES` lines, and marks a cut tail with an
        ASCII ``...`` trimmed so the last line still fits the wrap width.

        :param line: The heading line to wrap.
        :returns: The heading, with newline separators between its lines.
        """
        width = cls.STEP_HEADING_WRAP_CHARS
        lines: list[str] = []
        current = ""
        for word in line.split():
            if not current:
                current = word
            elif len(current) + 1 + len(word) <= width:
                current = f"{current} {word}"
            else:
                lines.append(current)
                current = word
        if current:
            lines.append(current)
        if len(lines) <= cls.STEP_HEADING_MAX_LINES:
            return "\n".join(lines)
        kept = lines[: cls.STEP_HEADING_MAX_LINES]
        ellipsis = "..."
        if len(kept[-1]) + len(ellipsis) > width:
            kept[-1] = kept[-1][: width - len(ellipsis)].rstrip()
        kept[-1] = f"{kept[-1]}{ellipsis}"
        return "\n".join(kept)

    @staticmethod
    def _group_coverage(group: list[tuple[int, Mapping[str, Any], str]]) -> str:
        """Return one muted coverage line for a group of permission requests.

        The line counts the requests under a heading by the ``kind`` the
        payload carries (``outside`` / ``sensitive``), so the user sees how
        many paths a step needs: ``3 paths: 2 outside the project, 1
        sensitive``.  The noun is singular for a single path, a zero-count
        category is omitted, and a request with a missing or unknown ``kind``
        is counted in a trailing ``unknown`` bucket only when non-zero.

        :param group: The ``(index, request, hint)`` rows under one heading.
        :returns: The coverage line, or ``""`` for an empty group.
        """
        outside = sensitive = unknown = 0
        for _, request, _ in group:
            kind = request.get("kind")
            if kind == "outside":
                outside += 1
            elif kind == "sensitive":
                sensitive += 1
            else:
                unknown += 1
        total = outside + sensitive + unknown
        if not total:
            return ""
        parts = [
            f"{count} {label}"
            for count, label in (
                (outside, "outside the project"),
                (sensitive, "sensitive"),
                (unknown, "unknown"),
            )
            if count
        ]
        noun = "path" if total == 1 else "paths"
        return f"{total} {noun}: " + ", ".join(parts)

    @classmethod
    def _group_also(cls, group: list[tuple[int, Mapping[str, Any], str]]) -> str:
        """Return one muted ``Also serves step N`` line for a group of requests.

        A request that serves several plan steps is shown under its lowest
        number (see :meth:`_groups`).  The further steps are unioned across the
        whole group, sorted and de-duplicated, so several multi-step requests
        produce one line beneath the heading instead of one hint per row.

        :param group: The ``(index, request, hint)`` rows under one heading.
        :returns: The ``Also serves step ...`` line, or ``""`` when no request
            serves more than one step.
        """
        numbers: set[int] = set()
        for _, request, _ in group:
            numbers.update(cls._request_steps(request)[1:])
        if not numbers:
            return ""
        return "Also serves step " + ", ".join(str(n) for n in sorted(numbers))

    @classmethod
    def _groups(
        cls, requests: list[Any]
    ) -> list[tuple[str, list[tuple[int, Mapping[str, Any], str]]]]:
        """Group the requests under their plan-step headings.

        Each request may carry its own display-only ``steps`` context.  A
        request is placed under the heading of its lowest step number, keeping
        its global display number and its ``perm-{index}`` radio ids; a request
        that also serves further steps gets a bounded ``Also serves step N``
        hint.  Step-less requests go to a trailing :attr:`OTHER_HEADING`
        bucket, shown only when at least one request carries a step.  When no
        request carries step context the whole payload is returned as one
        unheaded group, so the flat layout is unchanged.

        :param requests: The serialized requests, in payload order.
        :returns: ``(heading, [(index, request, hint), ...])`` pairs; the
            heading is empty for the flat layout.
        """
        entries = [
            (index, request)
            for index, request in enumerate(requests, start=1)
            if isinstance(request, Mapping)
        ]
        member_steps: dict[int, list[int]] = {}
        summaries: dict[int, str] = {}
        for index, request in entries:
            member_steps[index] = cls._request_steps(request)
            steps = request.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                number = step.get("step_number")
                if not isinstance(number, int) or summaries.get(number):
                    continue
                text = str(step.get("summary") or "").strip()
                if text:
                    summaries[number] = text

        if not any(member_steps.get(index) for index, _ in entries):
            return [("", [(index, request, "") for index, request in entries])]

        buckets: dict[int, list[tuple[int, Mapping[str, Any], str]]] = {}
        others: list[tuple[int, Mapping[str, Any], str]] = []
        for index, request in entries:
            numbers = member_steps.get(index) or []
            if not numbers:
                others.append((index, request, ""))
                continue
            also = ""
            if len(numbers) > 1:
                also = "Also serves step " + ", ".join(str(n) for n in numbers[1:])
            buckets.setdefault(numbers[0], []).append((index, request, also))

        groups = [
            (cls._step_heading(number, summaries.get(number, "")), buckets[number])
            for number in sorted(buckets)
        ]
        if others:
            groups.append((cls.OTHER_HEADING, others))
        return groups

    @classmethod
    def _per_path_headings(cls, requests: list[Any]) -> dict[int, tuple[str, str]]:
        """Return each request's own ``Step N: summary`` heading and coverage.

        With more than one requested path the plan-step heading moves into the
        path's own pane (ADR-0007), so a long ask can be read path by path
        instead of scanning headings far above the decision they label.  A
        request is labelled with its lowest step number and that step's summary
        from the request's own ``steps`` context; the group's aggregate
        coverage line is attached to the group's first path only, so the counts
        appear once per group rather than once per path.  The key is the
        request's global 1-based display number, the same number its
        ``perm-{index}`` radio ids use, so the read-back is unchanged.

        :param requests: The serialized requests, in payload order.
        :returns: ``{index: (heading, coverage)}``; a request carrying no step
            context is absent, so it renders no heading.
        """
        headings: dict[int, tuple[str, str]] = {}
        for heading, group in cls._groups(requests):
            coverage = cls._group_coverage(group) if heading else ""
            for position, (index, request, _) in enumerate(group):
                numbers = cls._request_steps(request)
                if not numbers:
                    continue
                summary = ""
                steps = request.get("steps")
                if isinstance(steps, list):
                    for step in steps:
                        if not isinstance(step, Mapping):
                            continue
                        if step.get("step_number") == numbers[0]:
                            summary = str(step.get("summary") or "")
                            break
                headings[index] = (
                    cls._step_heading(numbers[0], summary),
                    coverage if position == 0 else "",
                )
        return headings

    def compose(self) -> ComposeResult:
        """Compose one heading per plan step, then that step's requests."""
        with VerticalScroll(id="perm-text", classes="hitl-text"):
            yield SelectableStatic("Permission required", id="perm-title")
            question = self.ask.get("question")
            if question:
                yield SelectableStatic(str(question), id="perm-question")
            requests = self._requests()
            # Display-only plan-step context: the work each requested path serves.
            # ``markup=False`` so the model-authored summary is never parsed as Rich
            # markup; absent context renders nothing.  Per-request step context is
            # grouped into the blocks below, so these heading lines are kept only
            # for a legacy payload whose step context sits on the ask alone.
            if not any(
                self._request_steps(request)
                for request in requests
                if isinstance(request, Mapping)
            ):
                for step_line in self._step_lines(self.ask):
                    yield self._step_static(step_line)
            # With several requested paths the plan-step heading moves into
            # each path's own pane, so the ask is read path by path; a single
            # path keeps the flat layout unchanged.
            per_path_headings = (
                self._per_path_headings(requests) if len(requests) > 1 else {}
            )
            shown = False
            for heading, group in self._groups(requests):
                if heading and not per_path_headings:
                    yield self._step_static(heading, self._group_coverage(group))
                    also_serves = self._group_also(group)
                    if also_serves:
                        yield SelectableStatic(
                            also_serves, classes="hitl-hint", markup=False
                        )
                for index, request, hint in group:
                    if shown:
                        yield Rule()
                    shown = True
                    per_path = per_path_headings.get(index)
                    with Vertical(classes="perm-request"):
                        if per_path is not None:
                            yield self._step_static(*per_path)
                        yield SelectableStatic(
                            f"{index}. {self._title(request)}", markup=False
                        )
                        if hint and per_path is not None:
                            yield SelectableStatic(
                                hint, classes="hitl-hint", markup=False
                            )
                        scope = _permission_scope(request)
                        if scope:
                            yield SelectableStatic(
                                scope, classes="hitl-hint", markup=False
                            )
                        hint = self._hint_renderable(request)
                        if hint:
                            yield SelectableStatic(
                                hint, classes="hitl-hint", markup=False
                            )
                        coverage = self._coverage(request)
                        if coverage:
                            yield SelectableStatic(
                                coverage, classes="hitl-hint", markup=False
                            )
                        radio_index = index - 1
                        with RadioSet(id=f"perm-{radio_index}"):
                            for option in self._options(request):
                                yield RadioButton(
                                    _PERMISSION_OPTION_LABELS[option],
                                    id=f"perm-{radio_index}-{option}",
                                    value=option == "deny",
                                )
        with Vertical(classes="hitl-footer"), Horizontal(classes="actions"):
            yield action_button("Submit", id="perm-submit", variant="primary")
            yield action_button("Cancel", id="perm-cancel", variant="default")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Submit the decisions or cancel.

        :param event: The ``Button.Pressed`` event.
        """
        if event.button.id == "perm-submit":
            self._submit()
        elif event.button.id == "perm-cancel":
            self.action_cancel()

    def _submit(self) -> None:
        """Post one decision per requested path."""
        decisions: list[dict[str, str]] = []
        for index, request in enumerate(self._requests()):
            radio_set = self.query_one(f"#perm-{index}", RadioSet)
            options = self._options(request)
            pressed = radio_set.pressed_index
            decision = options[pressed] if 0 <= pressed < len(options) else "deny"
            decisions.append({"key": _permission_key(request), "decision": decision})
        self.post_message(self.Decided(HitlDecision({"decisions": decisions})))
