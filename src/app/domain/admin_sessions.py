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

__all__ = ["RESPOND_SOON", "STARTING_SOON", "AdminSessionSearch", "AdminSessionSort"]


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
