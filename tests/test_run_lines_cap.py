"""RunState.lines is capped: newest lines stay, `dropped` keeps the true total,
and every monitor client keeps streaming after the trim."""

import asyncio
import sys
from unittest.mock import MagicMock

import pytest

from nicegui_kit import run_monitor, run_pool

CAP = 100


@pytest.fixture(autouse=True)
def _pool(monkeypatch: pytest.MonkeyPatch):
    run_pool.reset_pool_for_tests()
    monkeypatch.setattr(run_pool, "MAX_RUN_LINES", CAP)
    yield
    run_pool.reset_pool_for_tests()


def _state() -> run_pool.RunState:
    return run_pool.RunState(run_id="r", argv=["x"], status=run_pool.RUNNING)


def _feed(state: run_pool.RunState, start: int, stop: int) -> None:
    for i in range(start, stop):
        run_pool._append_line(state, str(i))


def _client() -> tuple[run_monitor.RunView, list[str]]:
    """A monitor view with fake widgets and the list of lines pushed into its log."""
    view = run_monitor.RunView(*(MagicMock() for _ in range(7)))
    view.log_caption.text = ""
    pushed: list[str] = []
    view.log.push.side_effect = pushed.append  # pyright: ignore[reportAttributeAccessIssue]
    return view, pushed


def _numbers(start: int, stop: int) -> list[str]:
    return [str(i) for i in range(start, stop)]


def test_newest_lines_are_kept_and_the_total_stays_true() -> None:
    state = _state()
    for i in range(1000):
        run_pool._append_line(state, str(i))
        assert len(state.lines) <= CAP
    assert isinstance(state.lines, list)
    assert state.lines == _numbers(state.dropped, 1000)
    assert len(state.lines) >= CAP * 9 // 10


def test_long_lines_are_capped_by_total_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_pool, "MAX_RUN_CHARS", 1000)
    state = _state()
    for _ in range(50):
        run_pool._append_line(state, "x" * 300)
        assert sum(map(len, state.lines)) <= 1000
    assert state.lines and state.dropped + len(state.lines) == 50


def test_every_client_keeps_streaming_after_the_trim() -> None:
    state = _state()
    fast, fast_pushed = _client()
    slow, slow_pushed = _client()
    _feed(state, 0, 50)
    run_monitor._update_run_view(fast, state)
    run_monitor._update_run_view(slow, state)
    for start in range(50, 500, 30):  # fast ticks often, past the cap many times
        _feed(state, start, start + 30)
        run_monitor._update_run_view(fast, state)
    assert fast_pushed == _numbers(0, 500)

    run_monitor._update_run_view(slow, state)  # behind by far more than the cap
    assert slow_pushed == _numbers(0, 50) + state.lines
    late, late_pushed = _client()
    run_monitor._update_run_view(late, state)
    assert late_pushed == state.lines

    _feed(state, 500, 503)
    for view, pushed in ((fast, fast_pushed), (slow, slow_pushed), (late, late_pushed)):
        run_monitor._update_run_view(view, state)
        assert pushed[-4:] == _numbers(499, 503)
        assert "503" in view.log_caption.text and str(state.dropped) in view.log_caption.text


def test_a_client_far_behind_gets_only_the_lines_the_log_can_show() -> None:
    state = _state()
    _feed(state, 0, 50)
    view, pushed = _client()
    run_monitor._update_run_view(view, state, 10)
    assert pushed == _numbers(40, 50)
    assert view.log_caption.text == "Вывод: 50 строк"  # the count stays true

    _feed(state, 50, 53)
    run_monitor._update_run_view(view, state, 10)
    assert pushed == _numbers(40, 53)  # no gap and no repeat on the next tick


def test_caption_says_nothing_about_dropping_below_the_cap() -> None:
    state = _state()
    _feed(state, 0, 3)
    view, _ = _client()
    run_monitor._update_run_view(view, state)
    assert view.log_caption.text == "Вывод: 3 строки"


def test_real_run_gives_on_line_every_line_and_the_report_the_tail() -> None:
    seen: list[str] = []
    argv = [sys.executable, "-c", "for i in range(1000): print(i)"]

    async def scenario() -> run_pool.RunState:
        tasks: list[asyncio.Task] = []
        state = run_pool.submit(
            argv, on_line=seen.append, spawn=lambda coro, name=None: tasks.append(asyncio.create_task(coro)),
        )
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert state is not None
        return state

    state = asyncio.run(scenario())
    assert seen == _numbers(0, 1000)
    assert len(state.lines) <= CAP and state.dropped + len(state.lines) == 1000
    assert run_monitor._chat_report(state, 3).endswith("\n\n997\n998\n999")
