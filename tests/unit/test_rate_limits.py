"""The sliding window behind the free/busy budget (decision 242)."""

from __future__ import annotations

from app.domain.rate_limits import KeyedSlidingWindows, SlidingWindow, retry_after_seconds


def test_the_limit_is_allowed_and_the_next_is_refused() -> None:
    window = SlidingWindow(limit=3, window_seconds=60)

    assert [window.allow(now=t) for t in (0.0, 1.0, 2.0)] == [True, True, True]
    assert window.allow(now=10.0) is False


def test_the_window_slides_rather_than_resetting_on_a_boundary() -> None:
    """Three at 0 to 2s: a fourth at 59s is refused, at 60s it is allowed,
    because only then has the first left the last minute."""
    window = SlidingWindow(limit=3, window_seconds=60)
    for t in (0.0, 1.0, 2.0):
        window.allow(now=t)

    assert window.allow(now=59.0) is False
    assert window.allow(now=60.0) is True
    assert window.allow(now=60.5) is False


def test_a_refusal_is_not_counted() -> None:
    window = SlidingWindow(limit=1, window_seconds=60)
    window.allow(now=0.0)
    for t in range(1, 30):
        window.allow(now=float(t))

    assert window.allow(now=60.0) is True


def test_refusals_count_the_current_spell_so_it_is_reported_once() -> None:
    window = SlidingWindow(limit=1, window_seconds=60)
    window.allow(now=0.0)

    window.allow(now=1.0)
    first = window.refusals
    window.allow(now=2.0)

    assert (first, window.refusals) == (1, 2)
    window.allow(now=61.0)
    assert window.refusals == 0


def test_take_names_only_the_first_refusal_of_a_spell() -> None:
    """The one a caller logs (decisions 242, 347): never one line per request."""
    window = SlidingWindow(limit=1, window_seconds=60)

    assert window.take(now=0.0) == (True, False)
    assert window.take(now=1.0) == (False, True)
    assert window.take(now=2.0) == (False, False)
    assert window.take(now=61.0) == (True, False)
    assert window.take(now=62.0) == (False, True)


def test_wait_is_zero_while_allowed_and_then_until_the_oldest_leaves() -> None:
    window = SlidingWindow(limit=2, window_seconds=60)
    assert window.wait(now=0.0) == 0.0
    window.allow(now=0.0)
    window.allow(now=10.0)

    assert window.wait(now=15.0) == 45.0
    assert window.wait(now=60.0) == 0.0


def test_keyed_windows_count_each_key_apart() -> None:
    windows = KeyedSlidingWindows(limit=1, window_seconds=60, max_keys=10)

    assert windows.window("a").allow(now=0.0) is True
    assert windows.window("a").allow(now=1.0) is False
    assert windows.window("b").allow(now=1.0) is True


def test_keyed_windows_forget_the_least_recently_used_past_the_bound() -> None:
    windows = KeyedSlidingWindows(limit=1, window_seconds=60, max_keys=2)
    windows.window("a").allow(now=0.0)
    windows.window("b").allow(now=0.0)
    windows.window("a")  # used again, so "b" is the oldest

    windows.window("c").allow(now=0.0)

    assert windows.window("a").allow(now=1.0) is False
    assert windows.window("b").allow(now=1.0) is True


def test_retry_after_is_whole_seconds_rounded_up_and_at_least_one() -> None:
    window = SlidingWindow(1, window_seconds=60.0)
    assert window.allow(100.0)

    assert window.retry_after(100.0) == 60
    assert window.retry_after(159.2) == 1
    assert window.retry_after(150.5) == 10
    # Allowed again: still never zero, so a header is always a real wait.
    assert window.retry_after(200.0) == 1


def test_retry_after_seconds_rounds_up_and_is_never_below_one() -> None:
    assert retry_after_seconds(59.01) == 60
    assert retry_after_seconds(60.0) == 60
    assert retry_after_seconds(0.2) == 1
    assert retry_after_seconds(0.0) == 1
    assert retry_after_seconds(-5.0) == 1
