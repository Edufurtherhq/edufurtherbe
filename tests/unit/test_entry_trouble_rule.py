"""Entry trouble (decision 392): a party who pressed Join and never reached the
room, without a request or a database.

The rule is a truth table over three facts the participant row carries (presses
since Daily last saw them, the first of those presses, whether they are in the
room now) and the clock, so it is asserted here at its boundaries.
"""

from __future__ import annotations

import datetime as dt

import pytest

from app.domain.attendance import (
    ENTRY_TROUBLE_AFTER,
    ENTRY_TROUBLE_PRESSES,
    has_entry_trouble,
)

NOW = dt.datetime(2026, 12, 20, 21, 5, tzinfo=dt.UTC)


def test_the_thresholds_are_the_measured_ones() -> None:
    """Two presses, or five minutes: the loop shows on the second press, and the
    slowest real join since cutover took a little over four minutes (20 Dec
    production read)."""
    assert ENTRY_TROUBLE_PRESSES == 2
    assert dt.timedelta(minutes=5) == ENTRY_TROUBLE_AFTER


def test_a_second_unanswered_press_is_trouble() -> None:
    """The 20 Dec loop: back on the page and pressing again within seconds."""
    assert has_entry_trouble(
        presses=2, pending_since=NOW - dt.timedelta(seconds=11), in_room=False, now=NOW
    )


def test_one_press_is_not_trouble_before_five_minutes() -> None:
    """Somebody on Daily's camera check, or still loading, has pressed once."""
    just_before = NOW - ENTRY_TROUBLE_AFTER + dt.timedelta(seconds=1)
    assert not has_entry_trouble(presses=1, pending_since=just_before, in_room=False, now=NOW)


def test_one_press_is_trouble_from_five_minutes() -> None:
    """The 11 Dec mentor pressed once and never reached the room."""
    assert has_entry_trouble(
        presses=1, pending_since=NOW - ENTRY_TROUBLE_AFTER, in_room=False, now=NOW
    )


@pytest.mark.parametrize("presses", [2, 7])
def test_somebody_in_the_room_has_no_trouble(presses: int) -> None:
    """In the room now is the answer, however the presses read."""
    assert not has_entry_trouble(
        presses=presses, pending_since=NOW - dt.timedelta(hours=1), in_room=True, now=NOW
    )


def test_no_unanswered_press_is_no_trouble() -> None:
    """Daily saw them after their last press, which clears both facts."""
    assert not has_entry_trouble(presses=0, pending_since=None, in_room=False, now=NOW)
