"""The session read's field set, and how one answer reads as a line of text."""

from __future__ import annotations

from typing import Any

import pytest

from app.api.schemas.sessions import SessionRead
from app.infra.db.session_answer_rows import preview_text


def test_the_session_read_has_exactly_these_fields() -> None:
    """A field added or dropped here is a contract change the frontend must hear of."""
    assert set(SessionRead.model_fields) == {
        "id",
        "mentor_id",
        "mentee_id",
        "mentor",
        "mentee",
        "session_type_id",
        "session_type",
        "status",
        "starts_at",
        "duration_minutes",
        "topic",
        "booking_message",
        "meeting_provider",
        "meeting_url",
        "meet_invite_email",
        "respond_by",
        "join_opens_at",
        "join_closes_at",
        # #379: until when `/door` hands back a way in. Optional in the spec, so
        # adding it cannot fail a client that validates against the old one.
        "door_closes_at",
        "created_at",
        "suggestion",
        "answers_preview",
        "mentee_attendance_rate",
        # The rate's denominator, the pending card's "(12 sessions)". Not
        # optional in the spec: tell the FE before merging (it marks fields required).
        "mentee_attendance_sessions",
        # Until when the mentee's cancellation refunds (MENTEE_CANCEL_REFUND_HOURS).
        "refund_until",
        # Whether the viewer said why they missed it (Session Join PRD).
        "missed_reason_sent",
        # Who cancelled, mentor or mentee (FE bookings request #11).
        "cancelled_by",
        # When the mentee reminded the mentor about the request (decision 294).
        "reminder_sent_at",
        # Decision 392: when a Daily call nobody could open moved to Meet.
        # Optional in the spec, so the generated client keeps validating.
        "moved_to_meet_at",
    }


def _answer(**overrides: Any) -> dict[str, Any]:
    return {"text": None, "options": [], "file": None} | overrides


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (_answer(text="MSc Public Policy"), "MSc Public Policy"),
        (_answer(options=[{"text": "IELTS"}, {"text": "TOEFL"}]), "IELTS, TOEFL"),
        (_answer(file={"filename": "My CV.pdf"}), "My CV.pdf"),
        (_answer(), ""),
    ],
)
def test_an_answer_reads_as_one_line(answer: dict[str, Any], expected: str) -> None:
    assert preview_text(answer) == expected
