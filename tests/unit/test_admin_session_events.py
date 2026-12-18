"""The admin Sessions drawer's timeline cards (decision 389): one table from a
transition to its card, with a move drawn as one `moved` card."""

from __future__ import annotations

import pytest

from app.domain.admin_sessions import AdminSessionEventKind as Kind
from app.domain.admin_sessions import event_kind
from app.domain.enums import SessionReasonCode, SessionStatus

PENDING = SessionStatus.PENDING_MENTOR_APPROVAL


def test_a_creation_is_a_request() -> None:
    assert event_kind(None, PENDING, None) is Kind.REQUESTED


def test_a_creation_straight_into_confirmed_is_an_instant_booking() -> None:
    assert event_kind(None, SessionStatus.CONFIRMED, None) is Kind.CONFIRMED


@pytest.mark.parametrize("status", [PENDING, SessionStatus.CONFIRMED])
def test_the_creation_a_move_made_draws_nothing(status: SessionStatus) -> None:
    assert event_kind(None, status, None, starts_a_move=True) is None


def test_starting_a_move_changes_only_a_creation() -> None:
    assert event_kind(PENDING, SessionStatus.CONFIRMED, None, starts_a_move=True) is Kind.ACCEPTED


@pytest.mark.parametrize(
    ("from_status", "to_status", "kind"),
    [
        (PENDING, SessionStatus.CONFIRMED, Kind.ACCEPTED),
        (PENDING, SessionStatus.DECLINED, Kind.DECLINED),
        (PENDING, SessionStatus.WITHDRAWN, Kind.WITHDRAWN),
        (PENDING, SessionStatus.EXPIRED, Kind.EXPIRED),
        (SessionStatus.CONFIRMED, SessionStatus.CANCELLED, Kind.CANCELLED),
        (SessionStatus.CONFIRMED, SessionStatus.COMPLETED, Kind.SETTLED_COMPLETED),
        (SessionStatus.CONFIRMED, SessionStatus.NO_SHOW, Kind.SETTLED_NO_SHOW),
    ],
)
def test_each_transition_draws_its_card(
    from_status: SessionStatus, to_status: SessionStatus, kind: Kind
) -> None:
    assert event_kind(from_status, to_status, SessionReasonCode.OTHER) is kind


@pytest.mark.parametrize(
    ("from_status", "to_status"),
    [(SessionStatus.CONFIRMED, SessionStatus.CANCELLED), (PENDING, SessionStatus.WITHDRAWN)],
)
def test_an_ending_coded_rescheduled_is_the_move(
    from_status: SessionStatus, to_status: SessionStatus
) -> None:
    assert event_kind(from_status, to_status, SessionReasonCode.RESCHEDULED) is Kind.MOVED


def test_rescheduled_only_moves_a_cancel_or_a_withdrawal() -> None:
    # A decline is never a move, whatever code it carries.
    assert (
        event_kind(PENDING, SessionStatus.DECLINED, SessionReasonCode.RESCHEDULED) is Kind.DECLINED
    )


def test_a_move_ends_a_session_only_as_the_mentee_may() -> None:
    # Read off `TRANSITIONS`: the mentee's withdraw and cancel.
    assert {
        status
        for status in SessionStatus
        if status is not PENDING
        and event_kind(SessionStatus.CONFIRMED, status, SessionReasonCode.RESCHEDULED) is Kind.MOVED
    } == {SessionStatus.CANCELLED, SessionStatus.WITHDRAWN}


def test_every_status_a_transition_can_enter_has_a_card() -> None:
    for status in SessionStatus:
        if status is not PENDING:
            assert isinstance(event_kind(SessionStatus.CONFIRMED, status, None), Kind)
