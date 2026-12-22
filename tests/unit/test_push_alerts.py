"""Session alerts: pushes about a session that ride no email (decision 392)."""

from __future__ import annotations

import datetime as dt
from uuid import UUID

import pytest
from tests.unit.helpers.push_sessions import opens

from app.domain.notifications import Notification
from app.domain.push import (
    HIGH,
    SESSION_ALERTS,
    PushType,
    SessionAlert,
    push_event,
    session_push,
    session_push_spec,
)

SID = UUID("00000000-0000-7000-8000-0000000000aa")


@pytest.mark.parametrize("role", ["mentor", "mentee"])
def test_a_move_to_meet_pushes_whichever_party_did_not_move_it(role: str) -> None:
    """The caller names the recipient; either side may be told."""
    spec = session_push_spec(SessionAlert.MOVED_TO_MEET, recipient_role=role, moved=False)
    assert spec is not None
    shown = session_push(
        spec,
        notification=SessionAlert.MOVED_TO_MEET,
        session_id=SID,
        other_name="Ada",
        badge=0,
        ttl=spec.ttl,
    )

    assert shown.type is PushType.SESSION_CHANGED
    assert shown.title == "Your session moved to Google Meet"
    # Either party may move it, so the copy never says who was stuck.
    assert shown.body == "Ada moved your session to Google Meet. Tap to join there."
    # The session page, never the Meet link (ADR 0009: the page hands it over).
    assert opens(shown.url) == f"/sessions/{SID}"
    assert shown.urgency == HIGH


def test_a_move_push_is_about_now() -> None:
    """Short-lived: past the session it is wrong, not late."""
    assert SESSION_ALERTS[SessionAlert.MOVED_TO_MEET].ttl <= dt.timedelta(hours=1)


def test_an_alert_is_never_an_email() -> None:
    """No email template exists for one, so it must not collide with a member."""
    alerts = {alert.value for alert in SessionAlert}
    assert alerts.isdisjoint(member.value for member in Notification)


def test_an_outbox_row_reads_back_as_what_queued_it() -> None:
    assert push_event("session_moved_to_meet") is SessionAlert.MOVED_TO_MEET
    assert push_event("session_booked") is Notification.SESSION_BOOKED
