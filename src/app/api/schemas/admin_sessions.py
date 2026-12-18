"""The admin Sessions page: the status counts and the list's rows (decision 388).

Admin-only. A row's people are the session reads' own `PartyRead`, with the
email an admin may see, so one client mapper reads a party everywhere.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.api.schemas.common import SessionTypeRefRead
from app.api.schemas.sessions import PartyRead, party_of
from app.domain.enums import MeetingProvider, SessionStatus


class AdminSessionCountsRead(BaseModel):
    """How many sessions each status holds; every status, `0` when none."""

    pending_mentor_approval: int
    confirmed: int
    completed: int
    cancelled: int
    declined: int
    expired: int
    no_show: int
    withdrawn: int


class AdminSessionsSummaryRead(BaseModel):
    """The tiles: counts by status, and the two notes under them. Every figure
    follows `q`, `date_from` and `date_to`, never `status`."""

    counts: AdminSessionCountsRead
    total: int = Field(description="Every session the search finds, all statuses.")
    respond_soon: int = Field(
        description=(
            "Waiting on the mentor (`pending_mentor_approval`) with its deadline "
            "two hours away or less, including any already past. The deadline is "
            "`respond_by`, or the start for a request with none (a migrated one)."
        )
    )
    starting_soon: int = Field(description="Confirmed and starting within the next 24 hours.")

    @classmethod
    def of(cls, row: dict[str, int]) -> AdminSessionsSummaryRead:
        return cls(
            counts=AdminSessionCountsRead(**{s.value: row[s.value] for s in SessionStatus}),
            total=row["total"],
            respond_soon=row["respond_soon"],
            starting_soon=row["starting_soon"],
        )


class AdminSessionPartyRead(PartyRead):
    """One of the session's two people, as an admin sees them: the party
    shape every session read publishes, and their email."""

    email: str | None = Field(
        default=None, description="Their sign-in email; `null` when they deleted their account."
    )


class AdminSessionRowRead(BaseModel):
    """One session on the list: the latest of its move chain."""

    id: UUID
    status: SessionStatus
    session_type: SessionTypeRefRead | None = Field(
        description="The offering it was booked against; `null` on a migrated session with none."
    )
    mentee: AdminSessionPartyRead
    mentor: AdminSessionPartyRead = Field(
        description="`mentor.timezone` is the mentor's zone, for the hour as the mentor sees it."
    )
    starts_at: dt.datetime
    ends_at: dt.datetime
    duration_minutes: int
    requested_at: dt.datetime = Field(
        description=(
            "When this session was booked. For a session a move made, when the move was made."
        )
    )
    respond_by: dt.datetime | None = Field(
        description=(
            "The mentor's deadline to answer a request; `null` when the offering "
            "confirms instantly. Kept once the request is answered."
        )
    )
    meeting_provider: MeetingProvider | None
    rescheduled_from_session_id: UUID | None = Field(
        description="The session this one was moved from; `null` when it was booked directly."
    )
    cancelled_by: Literal["mentee", "mentor", "admin", "system"] | None = Field(
        description=(
            "Who called it off, while `cancelled`: a party as themselves, an "
            "admin, or the system. `null` on every other status, and on a "
            "cancellation that names nobody (a migrated booking)."
        )
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AdminSessionRowRead:
        return cls(
            id=row["id"],
            status=row["status"],
            session_type=SessionTypeRefRead.of(row["session_type_id"], row["session_type_name"]),
            mentee=AdminSessionPartyRead(
                **party_of(row, "mentee").model_dump(), email=row["mentee_email"]
            ),
            mentor=AdminSessionPartyRead(
                **party_of(row, "mentor").model_dump(), email=row["mentor_email"]
            ),
            starts_at=row["starts_at"],
            ends_at=row["ends_at"],
            duration_minutes=row["duration_minutes"],
            requested_at=row["requested_at"],
            respond_by=row["respond_by"],
            meeting_provider=row["meeting_provider"],
            rescheduled_from_session_id=row["rescheduled_from_session_id"],
            cancelled_by=row["cancelled_by"],
        )
