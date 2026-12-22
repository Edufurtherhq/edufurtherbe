"""What `test_sessions_transform.py` shares with other test modules."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.domain.bubble import EXPORT_TIMEZONE
from app.domain.transform.sessions import (
    SessionPlan,
    plan_sessions,
)

MENTOR = "1720393627919x464416579629646660"


MENTEE = "1751061686104x253709313178114300"


OTHER = "1749506597973x508378565841367300"


STRANGER = "9999999999999x000000000000000000"


USERS: list[dict[str, Any]] = [
    {"bubble_id": MENTOR, "Mentor": "m-1"},
    {"bubble_id": MENTEE},
    {"bubble_id": OTHER},
]


MEET_URL = "https://meet.google.com/ohd-gsnt-rbj"


def booking(**overrides: Any) -> dict[str, Any]:
    """A canonicalised ``SessionBooking`` row — cancelled by default.

    Cancelled because it is 92 of 105 rows in the export, so the default is the
    shape most assertions need rather than the one that reads most tidily.
    """
    record: dict[str, Any] = {
        "bubble_id": "sb-1",
        "\U0001f575Mentor": MENTOR,
        "Session Initiator": MENTEE,
        "SessionDateTime-UTC(Booked date)": "Sep 8, 2025 1:00 am",
        "Duration": "45",
        "sessionStatus": "Canceled",
        "SessionCancel (Y/N)❌": "yes",
        "Canceled By": MENTEE,
        "Session Cancel/Decline Message": "no longer needed",
        "Session topic": "Statement of Purpose",
        "\U0001f4ac Session booking Message": "please help",
        "Meeting venue": MEET_URL,
        "Creator": "(App admin)",
        "created_at": "Sep 6, 2025 11:44 am",
        "modified_at": "Sep 7, 2025 9:00 am",
    }
    record.update(overrides)
    return record


def tracker(**overrides: Any) -> dict[str, Any]:
    """A canonicalised ``SessionTracker`` row — an orphan by default."""
    record: dict[str, Any] = {
        "bubble_id": "st-1",
        "Mentor(this session)": MENTOR,
        "Mentee(userdatatype)": MENTEE,
        "session time": "Sep 8, 2025 1:00 am",
        "Session Duration": "45",
        "Canceled": "no",
        "TrackStatus(mentee)": "yes",
        "TrackStatus(Mentor)": "yes",
        "Last Joined(mentee)": "Sep 8, 2025 1:05 am",
        "Last Joined(Mentor)": "Sep 8, 2025 1:05 am",
        "meetinglink": MEET_URL,
        "Creator": MENTEE,
        "created_at": "Sep 6, 2025 11:44 am",
        "modified_at": "Sep 7, 2025 9:00 am",
    }
    record.update(overrides)
    return record


def calendar_row(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "bubble_id": "cs-1",
        "Creator": MENTOR,
        "meetingDuration-TxT": "45",
        "created_at": "Sep 1, 2025 9:00 am",
        "modified_at": "Sep 1, 2025 9:00 am",
    }
    record.update(overrides)
    return record


#: Before every fixture's session date, so no existing test is judged as past.
#: Tests of the time rules (decision 315) pass `as_of` explicitly.
EARLY = datetime(2025, 1, 1, tzinfo=UTC)


def plan(
    bookings: list[dict[str, Any]] | None = None,
    trackers: list[dict[str, Any]] | None = None,
    calendar: list[dict[str, Any]] | None = None,
    users: list[dict[str, Any]] | None = None,
    mentors: list[dict[str, Any]] | None = None,
    as_of: datetime = EARLY,
) -> SessionPlan:
    """``mentors`` defaults to empty, so every existing test exercises the
    fallback rather than the mapping — the venue and confirmation arrived with
    D88's contract step and none of these tests is about them."""
    return plan_sessions(
        USERS if users is None else users,
        bookings or [],
        trackers or [],
        [calendar_row()] if calendar is None else calendar,
        mentors or [],
        export_timezone=EXPORT_TIMEZONE,
        as_of=as_of,
    )


def attendance(mentor: str, mentee: str) -> dict[str, Any]:
    return {"TrackStatus(Mentor)": mentor, "TrackStatus(mentee)": mentee}


def completed_booking(**overrides: Any) -> dict[str, Any]:
    record = booking(
        sessionStatus="Completed",
        SessionTracker="st-1",
        **{"SessionCancel (Y/N)❌": "no", "Canceled By": None},
    )
    record.update(overrides)
    return record


#: The production export was taken 2026-11-08 03:00 UTC.
AS_OF = datetime(2026, 11, 8, 3, 0, tzinfo=UTC)
