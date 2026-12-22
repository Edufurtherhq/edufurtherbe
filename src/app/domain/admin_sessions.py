"""The admin Sessions page: its sorts, its two soon-windows and its search
(decision 388).

Read-only, like the Mentors page. **Each move chain is one row**, its latest
session: a move ends the old session as `cancelled` or `withdrawn` with
reason `rescheduled` and makes a new one (`predicates.moved_on`), so listing
both would count one booking twice.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.domain.enums import SessionParty, SessionReasonCode, SessionStatus
from app.domain.sessions import TRANSITIONS

__all__ = [
    "RESPOND_SOON",
    "STARTING_SOON",
    "AdminSessionEventKind",
    "AdminSessionSearch",
    "AdminSessionSort",
    "SessionActor",
    "event_kind",
]


class AdminSessionSort(StrEnum):
    """How the list is ordered. Each orders by one instant, then the id."""

    #: When the booking was made, newest first. The default.
    NEWEST_BOOKING = "newest_booking"
    #: When the booking was made, oldest first.
    OLDEST_BOOKING = "oldest_booking"
    #: The mentor's deadline (`respond_by`), earliest first, and the start for
    #: a session with none: the request closest to expiring leads.
    WAITING_LONGEST = "waiting_longest"
    #: The start, earliest first.
    STARTS_SOONEST = "starts_soonest"


#: A request is "respond soon" when its deadline is this close (or past).
RESPOND_SOON = dt.timedelta(hours=2)
#: A confirmed session is "starting soon" when it starts within this.
STARTING_SOON = dt.timedelta(hours=24)


@dataclass(frozen=True)
class AdminSessionSearch:
    """What narrows both the counts and the list; the status narrows only the
    list, so the tiles stay whole while one is picked.

    ``session_id`` is set when the search was a whole UUID: the move chain it is
    in, as that chain's latest session. Otherwise ``text`` is part of either
    person's name or email. ``starts_from`` and ``starts_until`` bound
    `starts_at`, both inclusive.
    """

    text: str | None = None
    session_id: UUID | None = None
    starts_from: dt.datetime | None = None
    starts_until: dt.datetime | None = None

    @classmethod
    def of(
        cls,
        q: str | None,
        starts_from: dt.datetime | None = None,
        starts_until: dt.datetime | None = None,
    ) -> AdminSessionSearch:
        """A whole UUID searches for that session's chain; anything else for a person."""
        term = (q or "").strip() or None
        session_id: UUID | None = None
        if term is not None:
            try:
                session_id = UUID(term)
            except ValueError:
                session_id = None
        return cls(
            text=None if session_id is not None else term,
            session_id=session_id,
            starts_from=starts_from,
            starts_until=starts_until,
        )


class SessionActor(StrEnum):
    """Who did something to a session, as the admin Sessions page names them
    (decision 388): a party as themselves, an admin through the console, or the
    system (a job or the API)."""

    MENTEE = "mentee"
    MENTOR = "mentor"
    ADMIN = "admin"
    SYSTEM = "system"


class AdminSessionEventKind(StrEnum):
    """One card on the drawer's timeline (decision 389)."""

    REQUESTED = "requested"
    #: Booked on an offering that confirms instantly: no request to answer.
    CONFIRMED = "confirmed"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    #: A move: the old session ending and the new one starting, as one card.
    MOVED = "moved"
    CANCELLED = "cancelled"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"
    #: A party's first Join press.
    JOINED = "joined"
    #: A party moved a Daily call nobody could get into to Google Meet
    #: (decision 392).
    MOVED_TO_MEET = "moved_to_meet"
    SETTLED_COMPLETED = "settled_completed"
    SETTLED_NO_SHOW = "settled_no_show"
    #: A party said why they missed it.
    MISSED_REASON_GIVEN = "missed_reason_given"


#: **The one table from a transition to its card**, by the status it entered.
#: Leaving `pending_mentor_approval` for `confirmed` is the mentor accepting;
#: a creation event (no prior status) is `event_kind`'s own case. A legacy
#: session settled without a recorded acceptance still reads by where it went.
_ENTERED = {
    SessionStatus.CONFIRMED: AdminSessionEventKind.ACCEPTED,
    SessionStatus.DECLINED: AdminSessionEventKind.DECLINED,
    SessionStatus.WITHDRAWN: AdminSessionEventKind.WITHDRAWN,
    SessionStatus.CANCELLED: AdminSessionEventKind.CANCELLED,
    SessionStatus.EXPIRED: AdminSessionEventKind.EXPIRED,
    SessionStatus.COMPLETED: AdminSessionEventKind.SETTLED_COMPLETED,
    SessionStatus.NO_SHOW: AdminSessionEventKind.SETTLED_NO_SHOW,
}

#: How a move ends the old session: the way the mentee may end it
#: (`ending_for`), so `cancelled`, or `withdrawn` while still a request, coded
#: `rescheduled` (`session_writer.transitions`).
_MOVE_ENDINGS = frozenset(
    rule.to
    for rule in TRANSITIONS.values()
    if SessionParty.MENTEE in rule.by and rule.to != SessionStatus.CONFIRMED
)


def event_kind(
    from_status: SessionStatus | None,
    to_status: SessionStatus,
    reason_code: SessionReasonCode | None,
    *,
    starts_a_move: bool = False,
) -> AdminSessionEventKind | None:
    """The card one `session_events` row draws, or ``None``. A creation is a
    request, or a confirmation when it was booked straight into `confirmed`,
    and nothing when it ``starts_a_move``: the ending it replaced is that
    move's one card. An ending coded `rescheduled` is the move; everything
    else is `_ENTERED`'s."""
    if from_status is None and starts_a_move:
        return None
    if from_status is None:
        return (
            AdminSessionEventKind.CONFIRMED
            if to_status == SessionStatus.CONFIRMED
            else AdminSessionEventKind.REQUESTED
        )
    if to_status in _MOVE_ENDINGS and reason_code == SessionReasonCode.RESCHEDULED:
        return AdminSessionEventKind.MOVED
    return _ENTERED[SessionStatus(to_status)]
