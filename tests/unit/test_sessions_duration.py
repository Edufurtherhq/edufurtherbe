"""Session length at load: the column CHECK, and the sessions that recorded none.

Split from `test_sessions_transform.py` by area (the 900-line rule).
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from tests.unit.helpers.sessions_transform import OTHER, booking, calendar_row, plan, tracker

from app.domain.transform.sessions import DEFAULT_DURATION_MINUTES

# --------------------------------------------------------------------------
# Duration, and the column CHECK
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["1", "4", "481", "forty-five"])
def test_a_duration_the_check_would_refuse_is_dropped(value: str) -> None:
    """Two dev trackers carry `1` and `4`. PR 2 proved the CHECK refuses them,
    so they are dropped here rather than aborting the load. A value that is
    present but impossible is a fact we cannot carry; a blank one is not."""
    result = plan([], [tracker(**{"Session Duration": value})])

    assert not result.sessions
    assert [row.legacy_bubble_id for row in result.dropped] == ["st-1"]


@pytest.mark.parametrize("blank", ["", None, "  "])
def test_a_tracker_with_no_length_takes_the_mentors_usual_one(blank: str | None) -> None:
    """Owner, 2026-11-14: 32 production sessions recorded no length. They load
    with the mentor's usual length, and each is named in the report."""
    result = plan(
        [],
        [tracker(**{"Session Duration": blank})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "60"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [60]
    assert result.duration_from_mentor == ("st-1",)
    assert not result.dropped


def test_a_booking_with_no_length_takes_the_mentors_usual_one() -> None:
    result = plan(
        [booking(Duration=None)],
        calendar=[calendar_row(**{"meetingDuration-TxT": "30"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [30]
    assert result.duration_from_mentor == ("sb-1",)
    assert not result.dropped


def test_a_blank_booking_takes_its_trackers_recorded_length() -> None:
    """The booking's own tracker recorded a length: that is a fact, not a guess."""
    result = plan(
        [booking(Duration=None, SessionTracker="st-1")],
        [tracker(**{"Session Duration": "20"})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "60"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [20]
    assert result.duration_from_mentor == ()


def test_no_length_and_no_calendar_takes_the_legacy_mode() -> None:
    result = plan([], [tracker(**{"Session Duration": None})], calendar=[])

    assert [row.duration_minutes for row in result.sessions] == [DEFAULT_DURATION_MINUTES]
    assert result.duration_from_default == ("st-1",)
    assert result.duration_from_mentor == ()


def test_a_recorded_length_is_kept() -> None:
    result = plan(
        [],
        [tracker(**{"Session Duration": "45"})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "60"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [45]
    assert result.duration_from_mentor == ()


def test_quarantine_and_drop_are_not_the_same_bucket() -> None:
    """A quarantined row cannot be attributed; a dropped one is fully
    attributed and fails a constraint. Folding them together buries a CHECK
    violation inside 'unattributable'."""
    result = plan(
        [],
        [
            tracker(bubble_id="st-1", **{"Mentee(userdatatype)": None, "Creator": "(App admin)"}),
            tracker(bubble_id="st-2", **{"Session Duration": "1"}),
        ],
    )

    assert [held.legacy_bubble_id for held in result.quarantined] == ["st-1"]
    assert [row.legacy_bubble_id for row in result.dropped] == ["st-2"]


def test_a_guessed_length_is_for_a_person_to_review() -> None:
    """The loader exits 2, not 0, so a freeze-window runbook never reads a
    guessed length as a clean run. Only the length bucket differs here."""
    loaded = plan([], [tracker(**{"Session Duration": None})], calendar=[calendar_row()])
    guessed = replace(loaded, booking_defaulted=())

    assert guessed.duration_from_mentor == ("st-1",)
    assert guessed.needs_review is True
    assert replace(guessed, duration_from_mentor=()).needs_review is False


# --------------------------------------------------------------------------
# A tracker's own session id (owner, 2026-11-14)
# --------------------------------------------------------------------------


def test_a_tracker_with_no_length_takes_its_bookings_recorded_one() -> None:
    """Three production trackers recorded no length, while the booking their
    session id names (dropped: no initiator) recorded 60, 60 and 30."""
    result = plan(
        [booking(**{"Session Initiator": None, "Duration": "60"})],
        [tracker(SessionID="sb-1", **{"Session Duration": None})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "30"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [60]
    assert result.duration_from_mentor == ()


def test_a_second_tracker_for_a_loaded_booking_is_absorbed_not_quarantined() -> None:
    """Its booking already loaded, with its mentee, through its own tracker. The
    extra tracker is a duplicate record of that session, not missing data."""
    duplicate = tracker(
        bubble_id="st-2",
        SessionID="sb-1",
        Creator="(App admin)",
        **{"Mentee(userdatatype)": None},
    )
    result = plan([booking(SessionTracker="st-1")], [tracker(SessionID="sb-1"), duplicate])

    assert [row.legacy_bubble_id for row in result.sessions] == ["sb-1"]
    assert result.quarantined == ()
    assert "st-2" in result.absorbed_trackers
    assert result.duplicate_trackers == ("st-2",)
    only_duplicate = replace(result, booking_defaulted=())
    assert only_duplicate.needs_review is True
    assert replace(only_duplicate, duplicate_trackers=()).needs_review is False


def test_a_second_tracker_at_a_different_start_is_its_own_session() -> None:
    """Not provably the same session, so it is not thrown away as a duplicate."""
    other = tracker(bubble_id="st-2", SessionID="sb-1", **{"session time": "Sep 9, 2025 1:00 am"})
    result = plan([booking(SessionTracker="st-1")], [tracker(SessionID="sb-1"), other])

    assert sorted(row.legacy_bubble_id for row in result.sessions) == ["sb-1", "st-2"]
    assert result.duplicate_trackers == ()


def test_a_numeric_zero_is_recorded_and_dropped_not_guessed() -> None:
    result = plan([], [tracker(**{"Session Duration": 0})])

    assert not result.sessions
    assert [row.legacy_bubble_id for row in result.dropped] == ["st-1"]


def test_an_impossible_length_on_the_linked_record_is_dropped_not_guessed() -> None:
    """The booking is blank and its tracker recorded 1: a fact the CHECK refuses."""
    result = plan(
        [booking(Duration=None, SessionTracker="st-1")],
        [tracker(**{"Session Duration": "1"})],
    )

    assert "sb-1" in [row.legacy_bubble_id for row in result.dropped]
    assert result.duration_from_mentor == ()


def test_a_second_tracker_with_another_mentee_is_its_own_session() -> None:
    """Same start, different mentee: not provably the same session."""
    other = tracker(bubble_id="st-2", SessionID="sb-1", **{"Mentee(userdatatype)": OTHER})
    result = plan([booking(SessionTracker="st-1")], [tracker(SessionID="sb-1"), other])

    assert result.duplicate_trackers == ()
    assert "st-2" in [row.legacy_bubble_id for row in result.sessions]


def test_a_tracker_at_another_start_does_not_borrow_the_bookings_length() -> None:
    other = tracker(
        bubble_id="st-2",
        SessionID="sb-1",
        **{"session time": "Sep 9, 2025 1:00 am", "Session Duration": None},
    )
    result = plan(
        [booking(SessionTracker="st-1", Duration="60")],
        [tracker(SessionID="sb-1"), other],
        calendar=[calendar_row(**{"meetingDuration-TxT": "30"})],
    )

    (row,) = [r for r in result.sessions if r.legacy_bubble_id == "st-2"]
    assert row.duration_minutes == 30
    assert result.duration_from_mentor == ("st-2",)


def test_a_tracker_borrows_a_dropped_bookings_length_only_at_the_same_start() -> None:
    """Another start is not provably the same session: its length is guessed."""
    result = plan(
        [booking(**{"Session Initiator": None, "Duration": "60"})],
        [
            tracker(
                SessionID="sb-1",
                **{"Session Duration": None, "session time": "Sep 9, 2025 1:00 am"},
            )
        ],
        calendar=[calendar_row(**{"meetingDuration-TxT": "30"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [30]
    assert result.duration_from_mentor == ("st-1",)


def test_a_tracker_a_dropped_booking_links_is_not_anothers_duplicate() -> None:
    """Booking sb-2 links st-2 directly but is dropped; st-2's SessionID names
    sb-1, which loaded with st-1. st-2 is sb-2's history, not sb-1's duplicate."""
    result = plan(
        [
            booking(SessionTracker="st-1"),
            booking(bubble_id="sb-2", SessionTracker="st-2", **{"Session Initiator": None}),
        ],
        [tracker(SessionID="sb-1"), tracker(bubble_id="st-2", SessionID="sb-1")],
    )

    assert result.duplicate_trackers == ()
    assert "st-2" in [row.legacy_bubble_id for row in result.sessions]


def test_a_blank_booking_does_not_take_a_length_from_a_tracker_at_another_start() -> None:
    result = plan(
        [booking(Duration=None, SessionTracker="st-1")],
        [tracker(**{"Session Duration": "20", "session time": "Sep 9, 2025 1:00 am"})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "60"})],
    )

    assert [row.duration_minutes for row in result.sessions] == [60]
    assert result.duration_from_mentor == ("sb-1",)


def test_a_tracker_beside_a_booking_that_loaded_without_one_is_for_a_person() -> None:
    """Same session as a booking that loaded with no tracker: it loads with the
    booking's recorded length, and the run is flagged rather than merged."""
    result = plan(
        [booking(SessionTracker=None, Duration="60")],
        [tracker(SessionID="sb-1", **{"Session Duration": None})],
        calendar=[calendar_row(**{"meetingDuration-TxT": "30"})],
    )

    (beside,) = [row for row in result.sessions if row.legacy_bubble_id == "st-1"]
    assert beside.duration_minutes == 60
    assert result.trackers_beside_booking == ("st-1",)
    flagged = replace(result, booking_defaulted=(), overlapping_live_windows=())
    assert flagged.needs_review is True
    assert replace(flagged, trackers_beside_booking=()).needs_review is False
