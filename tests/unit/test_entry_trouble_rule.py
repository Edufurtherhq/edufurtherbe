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
    COUNTED_CALL_PROBLEMS,
    ENTRY_TROUBLE_AFTER,
    ENTRY_TROUBLE_PRESSES,
    IN_ROOM_CALL_PROBLEMS,
    counted_problem,
    has_entry_trouble,
)
from app.domain.enums import CallOutcome, CallProblem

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
        presses=2,
        pending_since=NOW - dt.timedelta(seconds=11),
        reported=None,
        in_room=False,
        now=NOW,
    )


def test_one_press_is_not_trouble_before_five_minutes() -> None:
    """Somebody on Daily's camera check, or still loading, has pressed once."""
    just_before = NOW - ENTRY_TROUBLE_AFTER + dt.timedelta(seconds=1)
    assert not has_entry_trouble(
        presses=1, pending_since=just_before, reported=None, in_room=False, now=NOW
    )


def test_one_press_is_trouble_from_five_minutes() -> None:
    """The 11 Dec mentor pressed once and never reached the room."""
    assert has_entry_trouble(
        presses=1, pending_since=NOW - ENTRY_TROUBLE_AFTER, reported=None, in_room=False, now=NOW
    )


@pytest.mark.parametrize("presses", [2, 7])
def test_somebody_in_the_room_has_no_trouble(presses: int) -> None:
    """In the room now is the answer, however the presses read."""
    assert not has_entry_trouble(
        presses=presses,
        pending_since=NOW - dt.timedelta(hours=1),
        reported=None,
        in_room=True,
        now=NOW,
    )


def test_no_unanswered_press_is_no_trouble() -> None:
    """Daily saw them after their last press, which clears both facts."""
    assert not has_entry_trouble(
        presses=0, pending_since=None, reported=None, in_room=False, now=NOW
    )


def test_the_counted_problems_are_the_ones_meet_would_fix() -> None:
    """Decision 393 (owner, 2026-12-21): a call that will not open, or a camera
    blocked for our site only; the rest follow the person into Meet."""
    assert {
        CallProblem.JOIN_ERROR,
        CallProblem.LOAD_FAILED,
        CallProblem.BROWSER_UNSUPPORTED,
        CallProblem.CAM_BLOCKED_SITE,
    } == COUNTED_CALL_PROBLEMS
    assert {CallProblem.CAM_BLOCKED_SITE} == IN_ROOM_CALL_PROBLEMS


@pytest.mark.parametrize("reported", ["join_error", "load_failed", "browser_unsupported"])
def test_a_reported_failure_is_trouble_at_once_while_not_in_the_room(reported: str) -> None:
    assert has_entry_trouble(
        presses=0, pending_since=None, reported=reported, in_room=False, now=NOW
    )
    assert not has_entry_trouble(
        presses=0, pending_since=None, reported=reported, in_room=True, now=NOW
    )


def test_a_blocked_camera_for_this_site_is_trouble_even_in_the_room() -> None:
    assert has_entry_trouble(
        presses=0, pending_since=None, reported="cam_blocked_site", in_room=True, now=NOW
    )


def test_a_problem_is_counted_by_its_type_not_its_outcome() -> None:
    """The call page sends every failure but a load failure as `join_error`."""
    assert (
        counted_problem(CallOutcome.JOIN_ERROR, CallProblem.CAM_BLOCKED_SITE)
        is CallProblem.CAM_BLOCKED_SITE
    )
    assert counted_problem(CallOutcome.JOIN_ERROR, CallProblem.CAM_BLOCKED_OS) is None
    assert counted_problem(CallOutcome.JOIN_ERROR, CallProblem.CLOSED) is None
    assert counted_problem(CallOutcome.LOAD_FAILED, None) is CallProblem.LOAD_FAILED
    assert counted_problem(CallOutcome.JOINED, None) is None
    assert counted_problem(CallOutcome.LEFT, CallProblem.JOIN_ERROR) is None
