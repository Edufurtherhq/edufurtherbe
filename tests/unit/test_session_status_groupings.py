"""Each session-status grouping is declared once, in `domain.sessions`, and
every other grouping is built from those. These pin the members, so a status
moving between groupings is a decision a test names, not a side effect."""

from app.domain.analytics_events import SETTLED_EVENTS
from app.domain.attendance import DOOR_STATUSES
from app.domain.chats import CONNECTING_STATUSES, SESSION_WINDOW_STATUSES
from app.domain.enums import SessionStatus as S
from app.domain.sessions import (
    BOOKED_NOT_CANCELLED_STATUSES,
    BOOKED_STATUSES,
    LIVE_SESSION_STATUSES,
    NEVER_AGREED,
    SETTLED_STATUSES,
)
from app.domain.transform.sessions import AFTER_CONFIRMATION, JUDGED_BY_ATTENDANCE
from app.infra.db.models.sessions import FREES_THE_HOUR
from app.infra.db.wrap_platform import BOOKED_WENT_AHEAD


def test_each_declared_grouping_holds_exactly_its_members() -> None:
    assert LIVE_SESSION_STATUSES == (S.PENDING_MENTOR_APPROVAL, S.CONFIRMED)
    assert SETTLED_STATUSES == (S.COMPLETED, S.NO_SHOW)
    assert NEVER_AGREED == (S.DECLINED, S.WITHDRAWN, S.EXPIRED)
    assert BOOKED_STATUSES == (S.CONFIRMED, S.COMPLETED, S.CANCELLED, S.NO_SHOW)
    assert BOOKED_NOT_CANCELLED_STATUSES == (S.CONFIRMED, S.COMPLETED, S.NO_SHOW)


def test_every_status_is_waiting_never_agreed_or_booked_and_only_one() -> None:
    sides = [{S.PENDING_MENTOR_APPROVAL}, set(NEVER_AGREED), set(BOOKED_STATUSES)]

    assert set().union(*sides) == set(S)
    assert sum(len(side) for side in sides) == len(S)


def test_booked_not_cancelled_is_booked_less_cancelled_and_confirmed_or_settled() -> None:
    assert set(BOOKED_NOT_CANCELLED_STATUSES) == set(BOOKED_STATUSES) - {S.CANCELLED}
    assert (S.CONFIRMED, *SETTLED_STATUSES) == BOOKED_NOT_CANCELLED_STATUSES


def test_each_derived_grouping_equals_its_definition() -> None:
    assert frozenset(BOOKED_NOT_CANCELLED_STATUSES) == DOOR_STATUSES
    assert BOOKED_NOT_CANCELLED_STATUSES == SESSION_WINDOW_STATUSES
    assert BOOKED_STATUSES == CONNECTING_STATUSES
    assert frozenset(SETTLED_STATUSES) == JUDGED_BY_ATTENDANCE
    assert frozenset({*SETTLED_STATUSES, S.CANCELLED}) == AFTER_CONFIRMATION
    assert set(BOOKED_WENT_AHEAD) == set(S) - set(NEVER_AGREED)
    assert (*NEVER_AGREED, S.CANCELLED) == FREES_THE_HOUR
    assert set(SETTLED_EVENTS) == set(SETTLED_STATUSES)


def test_the_derived_groupings_keep_their_members() -> None:
    """The derivations above are only as good as the members they land on."""
    assert {S.CONFIRMED, S.COMPLETED, S.NO_SHOW} == DOOR_STATUSES
    assert {S.COMPLETED, S.NO_SHOW} == JUDGED_BY_ATTENDANCE
    assert {S.COMPLETED, S.NO_SHOW, S.CANCELLED} == AFTER_CONFIRMATION
    assert set(BOOKED_WENT_AHEAD) == {
        S.COMPLETED,
        S.NO_SHOW,
        S.CANCELLED,
        S.CONFIRMED,
        S.PENDING_MENTOR_APPROVAL,
    }
    assert FREES_THE_HOUR == (S.DECLINED, S.WITHDRAWN, S.EXPIRED, S.CANCELLED)
