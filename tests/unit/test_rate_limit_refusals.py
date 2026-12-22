"""The in-memory rate-limit refusal (`within_window`) and the retry wait both
clocks share (`window_retry_after`): the limit, one over, the rollover."""

from __future__ import annotations

import datetime as dt

import pytest

from app.api.deps import core
from app.api.deps.core import within_keyed_window, within_window
from app.core.errors import RateLimitedError
from app.domain.intake_files import UPLOAD_RATE_WINDOW
from app.domain.rate_limits import KeyedSlidingWindows, SlidingWindow, window_retry_after
from app.domain.writing_assist import DAILY_WINDOW


class _Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    ticking = _Clock(1000.0)
    monkeypatch.setattr(core.time, "monotonic", ticking)
    return ticking


def test_the_limit_passes_one_over_is_a_429_and_the_rollover_frees_it(clock: _Clock) -> None:
    window = SlidingWindow(limit=2, window_seconds=60.0)
    within_window(window, "slow down")
    clock.now += 10
    within_window(window, "slow down")  # exactly at the limit

    clock.now += 5
    with pytest.raises(RateLimitedError) as refused:
        within_window(window, "slow down")
    assert str(refused.value) == "slow down"
    # The first event leaves the window 60s after it, 45s from now.
    assert refused.value.retry_after_seconds == 45

    clock.now = 1000.0 + 59.9
    with pytest.raises(RateLimitedError):
        within_window(window, "slow down")
    clock.now = 1000.0 + 60.0  # the first event has left the last minute
    within_window(window, "slow down")


def test_only_the_first_refusal_of_a_spell_is_reported(clock: _Clock) -> None:
    window, seen = SlidingWindow(limit=1, window_seconds=60.0), []
    within_window(window, "no", on_first_refusal=lambda: seen.append(clock.now))
    for _ in range(3):
        with pytest.raises(RateLimitedError):
            within_window(window, "no", on_first_refusal=lambda: seen.append(clock.now))

    assert seen == [1000.0]


@pytest.mark.usefixtures("clock")
def test_a_keyed_window_refuses_one_key_and_not_another() -> None:
    windows = KeyedSlidingWindows(limit=1, window_seconds=60.0, max_keys=10)
    within_keyed_window(windows, ("token", "ada"), "no")
    with pytest.raises(RateLimitedError):
        within_keyed_window(windows, ("token", "ada"), "no")

    within_keyed_window(windows, ("token", "bea"), "no")
    within_keyed_window(windows, ("report", "ada"), "no")


@pytest.mark.parametrize(
    ("age", "expected"),
    [
        (dt.timedelta(minutes=59), 60),
        (dt.timedelta(minutes=59, seconds=30, microseconds=1), 30),
        (dt.timedelta(0), 3600),
        (dt.timedelta(hours=1), 1),
        (dt.timedelta(hours=2), 1),
    ],
    ids=["a-minute-left", "part-second-rounds-up", "just-made", "exactly-due", "overdue"],
)
def test_retry_after_is_the_wait_until_the_freeing_row_leaves_the_window(
    age: dt.timedelta, expected: int
) -> None:
    now = dt.datetime(2026, 12, 22, 12, tzinfo=dt.UTC)

    assert window_retry_after(now - age, now, UPLOAD_RATE_WINDOW) == expected


def test_retry_after_reads_the_window_it_is_given() -> None:
    now, day = dt.datetime(2026, 12, 22, 12, tzinfo=dt.UTC), DAILY_WINDOW

    assert window_retry_after(now - day + dt.timedelta(seconds=90.2), now, day) == 91
    assert window_retry_after(now - day, now, day) == 1
    assert window_retry_after(now - 2 * day, now, day) == 1
