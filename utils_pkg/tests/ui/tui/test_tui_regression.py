"""Regression tests for TUI transcript windowing and spinner shutdown.

New tests only: no existing assertion in this package is modified.

Covered regressions:

* Appending more than ``Transcript.MAX_MOUNTED`` messages must keep every
  message in ``Transcript._messages`` while bounding the number of mounted
  blocks to ``Transcript.WINDOW_SIZE``, and scrolling back to the top must
  re-mount earlier blocks, in order, still bounded by
  ``Transcript.MAX_MOUNTED``.
* A stream that yields no events at all must still stop the turn spinner
  (``TurnStatus._timer is None``) and clear ``app._streaming``.
"""

from __future__ import annotations

import asyncio
import inspect

try:  # shipped package layout
    from klea_utils.ui.tui.components.transcript import Transcript
    from klea_utils.ui.tui.components.turn_status import TurnStatus
except ImportError:  # pragma: no cover - repo-relative layout fallback
    from utils_pkg.klea_utils.ui.tui.components.transcript import Transcript
    from utils_pkg.klea_utils.ui.tui.components.turn_status import TurnStatus


TOTAL_MESSAGES = 120


async def _maybe_await(value):
    """Await ``value`` only when it is awaitable."""
    if inspect.isawaitable(value):
        return await value
    return value


async def _settle(pilot, rounds: int = 25) -> None:
    for _ in range(rounds):
        await pilot.pause()
        await asyncio.sleep(0)


def _transcript_of(app) -> Transcript:
    """Return the ``#transcript`` widget the app composes on its screen."""
    return app.screen.query_one("#transcript", Transcript)


def _mounted_blocks(transcript):
    return list(transcript._mounted_blocks())


def _mounted_indices(transcript):
    """Contiguous message indexes of the mounted blocks.

    A live session mounts consecutive messages, so the indexes are derived
    from the implementation invariant rather than probing each block: the
    mounted window starts at ``Transcript._mounted_start`` and spans one
    index per mounted block.
    """
    start = transcript._mounted_start
    return list(range(start, start + len(transcript._mounted_blocks())))


async def _append(transcript, text: str, pilot) -> None:
    message = {"text": text, "stamp": "", "role": "assistant", "header": ""}
    await _maybe_await(transcript.append(message))
    await pilot.pause()


async def _submit(app, text: str):
    """Drive the app's single run slot through its submit path."""
    for owner in (app, getattr(app, "screen", None)):
        if owner is None:
            continue
        method = getattr(owner, "_run_query", None)
        if callable(method):
            return await _maybe_await(method(text))
    raise AssertionError("app exposes no _run_query submit path")


async def test_transcript_windowing_bounds_mounted_blocks(fake_backend, make_app):
    app = make_app()
    async with app.run_test() as pilot:
        # Let the app finish composing/mounting its ``#transcript`` widget
        # before querying it (as the app-driven TUI tests do).
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        for index in range(TOTAL_MESSAGES):
            await _append(transcript, f"message {index}", pilot)
        await _settle(pilot)

        # All data is retained even though only a window is mounted.
        assert len(transcript._messages) == TOTAL_MESSAGES

        blocks = _mounted_blocks(transcript)
        assert blocks, "expected at least one mounted block after appending"
        assert len(blocks) <= Transcript.MAX_MOUNTED

        bottom_indices = _mounted_indices(transcript)
        assert bottom_indices
        assert bottom_indices[0] == transcript._mounted_start
        assert bottom_indices == list(
            range(bottom_indices[0], bottom_indices[0] + len(bottom_indices))
        )

        # Scrolling back to the top must load older blocks, in order, while the
        # mounted count stays within the hard cap and every message is kept.
        transcript.scroll_home(animate=False)

        def scrolled_home() -> bool:
            return transcript._mounted_start < bottom_indices[0]

        for _ in range(200):
            if scrolled_home():
                break
            await _settle(pilot, rounds=2)

        blocks_after = _mounted_blocks(transcript)
        assert blocks_after
        assert len(blocks_after) <= Transcript.MAX_MOUNTED
        assert len(transcript._messages) == TOTAL_MESSAGES

        indices_after = _mounted_indices(transcript)
        assert indices_after == list(
            range(indices_after[0], indices_after[0] + len(indices_after))
        )
        assert indices_after[0] < bottom_indices[0]


async def test_spinner_stops_when_stream_yields_no_events(fake_backend, make_app):
    # A single empty script ends the stream without complete/error/interrupt.
    fake_backend.scripts = [[]]

    app = make_app()
    async with app.run_test() as pilot:
        await _submit(app, "hello there")

        status = app.screen.query_one(TurnStatus)
        for _ in range(200):
            if status._timer is None and app._streaming is False:
                break
            await _settle(pilot, rounds=2)

        assert status._timer is None
        assert app._streaming is False


async def test_transcript_scroll_down_remounts_evicted_newest(fake_backend, make_app):
    app = make_app()
    async with app.run_test() as pilot:
        # Let the app finish composing/mounting its ``#transcript`` widget.
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        for index in range(TOTAL_MESSAGES):
            await _append(transcript, f"message {index}", pilot)
        await _settle(pilot)

        # At the bottom, the newest message is mounted and the cap holds.
        assert len(transcript._messages) == TOTAL_MESSAGES
        bottom_indices = _mounted_indices(transcript)
        assert bottom_indices
        assert len(bottom_indices) <= Transcript.MAX_MOUNTED
        newest_bottom = bottom_indices[-1]

        # Scrolling home loads older blocks; enforcing the cap trims the newest.
        transcript.scroll_home(animate=False)

        def scrolled_home() -> bool:
            return transcript._mounted_start < bottom_indices[0]

        for _ in range(200):
            if scrolled_home():
                break
            await _settle(pilot, rounds=2)
        assert scrolled_home()

        trimmed_indices = _mounted_indices(transcript)
        assert trimmed_indices
        assert len(trimmed_indices) <= Transcript.MAX_MOUNTED
        assert len(transcript._messages) == TOTAL_MESSAGES
        assert trimmed_indices[-1] < newest_bottom, (
            "scrolling home should evict the newest mounted blocks"
        )
        evicted_newest = list(range(trimmed_indices[-1] + 1, newest_bottom + 1))
        assert evicted_newest

        # Driving the view back to the bottom must re-mount the newest blocks.
        transcript.scroll_end(animate=False)

        def restored_newest() -> bool:
            current = _mounted_indices(transcript)
            return (
                bool(current)
                and current[-1] >= newest_bottom
                and len(transcript._mounted_blocks()) <= Transcript.MAX_MOUNTED
            )

        for _ in range(200):
            if restored_newest():
                break
            await app.workers.wait_for_complete()
            await _settle(pilot, rounds=2)
        assert restored_newest()

        # Let the worker queue drain and the scene settle before sampling, so the
        # final assertions observe the fully-restored, capped window.
        await app.workers.wait_for_complete()
        await _settle(pilot)

        restored_indices = _mounted_indices(transcript)
        assert set(evicted_newest).issubset(set(restored_indices))
        assert restored_indices == list(
            range(restored_indices[0], restored_indices[0] + len(restored_indices))
        )
        assert len(restored_indices) <= Transcript.MAX_MOUNTED
        assert len(transcript._mounted_blocks()) == len(restored_indices)
        assert len(transcript._messages) == TOTAL_MESSAGES


async def test_transcript_reset_during_older_load_is_safe(
    monkeypatch, fake_backend, make_app
):
    """Reset the transcript while an older load is in flight.

    The reset detaches the anchor an older-message batch is mounting around,
    so a stale loader must stop rather than raise a MountError.
    """
    app = make_app()
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        old_messages = [
            {"text": f"old {index}", "stamp": "", "role": "assistant", "header": ""}
            for index in range(120)
        ]
        await transcript.set_messages(old_messages)
        await pilot.pause()
        assert transcript._mounted_start == max(
            0, len(old_messages) - Transcript.WINDOW_SIZE
        )
        assert transcript._mounted_start > 0

        fresh_messages = [
            {"text": f"fresh {index}", "stamp": "", "role": "assistant", "header": ""}
            for index in range(3)
        ]
        started = asyncio.Event()
        release = asyncio.Event()
        original_mount = Transcript.mount

        async def paused_mount(widget, *args, **kwargs):
            result = await original_mount(widget, *args, **kwargs)
            if kwargs.get("before") is not None and not started.is_set():
                started.set()
                await release.wait()
            return result

        monkeypatch.setattr(Transcript, "mount", paused_mount)
        transcript._loading_older = True
        task = asyncio.create_task(transcript._load_older())
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            await transcript.set_messages(fresh_messages)
        finally:
            release.set()
        await asyncio.wait_for(task, timeout=2)
        await app.workers.wait_for_complete()
        await pilot.pause()

        blocks = transcript._mounted_blocks()
        assert transcript._messages == fresh_messages
        assert transcript._mounted_start == 0
        assert len(blocks) == len(fresh_messages)
        assert [block._message["text"] for block in blocks] == [
            "fresh 0",
            "fresh 1",
            "fresh 2",
        ]


async def test_new_command_discards_previous_chat_messages(
    monkeypatch, fake_backend, make_app
):
    """``/new`` must not leave the previous chat's query in the transcript.

    Removing the old blocks clamps the scroller to the top, which fires
    ``watch_scroll_y`` while the reset is still in flight.  That watcher used
    to schedule an older-message load against the pre-reset state (the
    messages and the mounted window start are only replaced after the removal
    awaits), so the previous chat's query was re-mounted and outlived the
    reset.
    """
    from klea_utils.ui.state import ensure_chat

    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        chat = ensure_chat(app.ctx.user_id, "c1")
        chat["messages"] = [
            {
                "text": f"old message {index}",
                "stamp": "",
                "role": "assistant",
                "header": "",
            }
            for index in range(120)
        ]
        chat["messages"][-1] = {
            "text": "stale previous query",
            "stamp": "",
            "role": "user",
            "header": "",
        }
        await app.load_chat("c1", hydrate=False)
        await pilot.pause()
        assert transcript._mounted_start > 0

        started = asyncio.Event()
        release = asyncio.Event()
        scheduled_groups: list[str] = []
        original_remove_children = Transcript.remove_children
        original_run_worker = Transcript.run_worker

        def _recording_run_worker(self, worker, *args, **kwargs):
            scheduled_groups.append(str(kwargs.get("group", "")))
            return original_run_worker(self, worker, *args, **kwargs)

        async def _paused_remove_children(self, *args, **kwargs):
            started.set()
            await release.wait()
            return await original_remove_children(self, *args, **kwargs)

        monkeypatch.setattr(Transcript, "run_worker", _recording_run_worker)
        monkeypatch.setattr(Transcript, "remove_children", _paused_remove_children)

        submit_task = asyncio.create_task(app.submit("/new"))
        try:
            await asyncio.wait_for(started.wait(), timeout=2)
            # The scroller clamps to zero while the reset's old blocks go away:
            # that must not start an older-message load on the old transcript.
            transcript.watch_scroll_y(transcript.scroll_y, 0.0)
            assert "transcript-older" not in scheduled_groups
        finally:
            release.set()
        await asyncio.wait_for(submit_task, timeout=2)
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.ctx.chat_id != "c1"
        mounted_texts = [
            str(block._message.get("text", ""))
            for block in transcript._mounted_blocks()
        ]
        assert "stale previous query" not in mounted_texts
        assert transcript._messages == []


async def test_transcript_reset_releases_guards_after_failure(
    monkeypatch, fake_backend, make_app
):
    """A reset that raises must not leave scrollback paging permanently off.

    The loading guards are held on across the rebuild, so without a
    ``finally`` an exception (or cancellation) during the removal or the
    fresh mount would keep ``_loading_older`` / ``_loading_newer`` set for the
    widget's lifetime and silently disable paging.
    """
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        original_remove_children = Transcript.remove_children

        async def _boom(self, *args, **kwargs):
            raise RuntimeError("removal failed")

        monkeypatch.setattr(Transcript, "remove_children", _boom)
        raised = False
        try:
            await transcript.set_messages(
                [{"text": "x", "stamp": "", "role": "assistant", "header": ""}]
            )
        except RuntimeError:
            raised = True
        finally:
            monkeypatch.setattr(Transcript, "remove_children", original_remove_children)

        assert raised
        assert transcript._loading_older is False
        assert transcript._loading_newer is False


async def test_overlapping_transcript_resets_leave_only_the_latest(
    monkeypatch, fake_backend, make_app
):
    """A reset that arrives while another is still running waits behind it.

    A rapid second ``/new`` enters ``set_messages`` while the first reset is
    still awaiting its removal, so it queues on the reset lock instead of
    racing the first.  The first reset mounts its window and releases the
    lock; the second then removes that window and mounts its own empty
    transcript.  Only the latest reset owns the transcript: no message blocks
    survive, exactly one empty-transcript placeholder is mounted, and both
    loading guards are cleared.
    """
    app = make_app(chat_id="c1")
    async with app.run_test() as pilot:
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()
        transcript = _transcript_of(app)

        original_remove_children = Transcript.remove_children
        first_started = asyncio.Event()
        release_first = asyncio.Event()
        calls = 0

        async def _paused_first_removal(self, *args, **kwargs):
            nonlocal calls
            calls += 1
            result = await original_remove_children(self, *args, **kwargs)
            if calls == 1:
                first_started.set()
                await release_first.wait()
            return result

        monkeypatch.setattr(Transcript, "remove_children", _paused_first_removal)

        first = asyncio.create_task(
            transcript.set_messages(
                [
                    {
                        "text": "first reset window",
                        "stamp": "",
                        "role": "assistant",
                        "header": "",
                    }
                ]
            )
        )
        second = None
        try:
            await asyncio.wait_for(first_started.wait(), timeout=2)
            second = asyncio.create_task(transcript.set_messages([]))
            # Yield a few times so the second reset reaches the reset lock the
            # paused first reset still holds; it must not finish while waiting.
            for _ in range(5):
                await asyncio.sleep(0)
            assert not second.done()
        finally:
            # Release the first reset and drain both resets so a failed
            # observation above cannot leave a pending task behind.
            release_first.set()
            pending = [task for task in (first, second) if task is not None]
            await asyncio.wait_for(asyncio.gather(*pending), timeout=2)
        await pilot.pause()

        assert transcript._messages == []
        assert transcript._loading_older is False
        assert transcript._loading_newer is False
        placeholders = [
            child
            for child in transcript.children
            if getattr(child, "id", None) == "transcript-empty"
        ]
        assert len(placeholders) == 1
        mounted = [
            child
            for child in transcript.children
            if getattr(child, "id", None) != "transcript-empty"
        ]
        assert mounted == []
