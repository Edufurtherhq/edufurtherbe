"""The admin Sessions page: the status counts and the list's rows (decision 388),
and one session's drawer (decision 389).

Admin-only. A row's people are the session reads' own `PartyRead`, with the
email an admin may see, so one client mapper reads a party everywhere.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.api.schemas.common import SessionTypeRefRead
from app.api.schemas.intake import SessionAnswerRead
from app.api.schemas.sessions import MissedReasonRead, PartyRead, party_of
from app.domain.admin_sessions import AdminSessionEventKind
from app.domain.enums import MeetingProvider, MissedReason, SessionReasonCode, SessionStatus

#: Who did something: a party as themselves, an admin, or the system.
Actor = Literal["mentee", "mentor", "admin", "system"]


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

    @classmethod
    def of(cls, row: dict[str, Any], side: str) -> AdminSessionPartyRead:
        return cls(**party_of(row, side).model_dump(), email=row[f"{side}_email"])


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
    cancelled_by: Actor | None = Field(
        description=(
            "Who called it off, while `cancelled`: a party as themselves, an "
            "admin, or the system. `null` on every other status, and on a "
            "cancellation that names nobody (a migrated booking)."
        )
    )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AdminSessionRowRead:
        return cls(
            **cls.fields_of(row),
            mentee=AdminSessionPartyRead.of(row, "mentee"),
            mentor=AdminSessionPartyRead.of(row, "mentor"),
        )

    @staticmethod
    def fields_of(row: dict[str, Any]) -> dict[str, Any]:
        """Every field but the people, which the drawer reads more of."""
        return {
            "id": row["id"],
            "status": row["status"],
            "session_type": SessionTypeRefRead.of(row["session_type_id"], row["session_type_name"]),
            "starts_at": row["starts_at"],
            "ends_at": row["ends_at"],
            "duration_minutes": row["duration_minutes"],
            "requested_at": row["requested_at"],
            "respond_by": row["respond_by"],
            "meeting_provider": row["meeting_provider"],
            "rescheduled_from_session_id": row["rescheduled_from_session_id"],
            "cancelled_by": row["cancelled_by"],
        }


class AdminSessionDrawerPartyRead(AdminSessionPartyRead):
    """One person on the drawer: the list's party (`joined_at` is their first
    Join press, `in_room_at` the room seeing them), and how the call went."""

    left_at: dt.datetime | None = Field(
        default=None, description="When the room last saw them leave; `null` when it never did."
    )
    time_in_room_minutes: int | None = Field(
        default=None,
        description=(
            "Whole minutes they were in the Daily room, their stays merged, so a "
            "rejoin is not counted twice. `null` when no finished stay is "
            "recorded: not on Daily, never joined, a migrated session, or still inside."
        ),
    )
    missed_reason: MissedReasonRead | None = Field(
        default=None,
        description=(
            "Why they said they missed it, as `GET /admin/sessions/{id}/missed-reasons` "
            "returns it; `null` when they sent none."
        ),
    )

    @classmethod
    def of(cls, row: dict[str, Any], side: str) -> AdminSessionDrawerPartyRead:
        reason = row[f"{side}_missed_reason"]
        return cls(
            **AdminSessionPartyRead.of(row, side).model_dump(),
            left_at=row[f"{side}_left_at"],
            time_in_room_minutes=row[f"{side}_time_in_room_minutes"],
            missed_reason=MissedReasonRead(**reason) if reason else None,
        )


class AdminSessionEventRead(BaseModel):
    """One card on the drawer's timeline. Oldest first, across the whole move
    chain."""

    kind: AdminSessionEventKind = Field(
        description=(
            "`requested` or `confirmed` (booked straight in) opens a booking; "
            "`moved` is one card for a move, never also its `cancelled` or "
            "`withdrawn`; `joined` is a party's first Join press; `moved_to_meet` is a "
            "party moving a Daily call nobody could get into to Google Meet."
        )
    )
    actor: Actor | None = Field(
        description="Who did it; `null` for a person nobody recorded (a migrated event)."
    )
    at: dt.datetime
    reason_code: SessionReasonCode | MissedReason | None = Field(
        default=None,
        description=(
            "The coded reason. On `missed_reason_given` it is the missed reason "
            "(`MissedReason`); elsewhere the transition's, as the session history reads it."
        ),
    )
    reason_text: str | None = Field(
        default=None,
        description="What the person wrote; on `missed_reason_given`, their note.",
    )
    from_starts_at: dt.datetime | None = Field(
        default=None, description="On `moved`, the time it moved from; else `null`."
    )
    to_starts_at: dt.datetime | None = Field(
        default=None, description="On `moved`, the time it moved to; else `null`."
    )
    previous_session_id: UUID | None = Field(
        default=None, description="On `moved`, the session that was moved; else `null`."
    )
    next_session_id: UUID | None = Field(
        default=None, description="On `moved`, the session the move made; else `null`."
    )


class AdminSessionRead(AdminSessionRowRead):
    """One session in full, for the drawer: the list's row and more."""

    mentee: AdminSessionDrawerPartyRead
    mentor: AdminSessionDrawerPartyRead = Field(
        description="`mentor.timezone` is the mentor's zone, for the hour as the mentor sees it."
    )
    topic: str | None
    booking_message: str | None
    answers: list[SessionAnswerRead] = Field(
        description="The intake, as `GET /sessions/{id}/answers` returns it to the mentor."
    )
    measured_minutes: int | None = Field(
        description=(
            "Minutes both were in the Daily room together; `null` when nothing "
            "measured it (Meet, a migrated session, or records not read yet)."
        )
    )
    events: list[AdminSessionEventRead]

    @classmethod
    def from_detail(cls, row: dict[str, Any], answers: list[dict[str, Any]]) -> AdminSessionRead:
        return cls(
            **cls.fields_of(row),
            mentee=AdminSessionDrawerPartyRead.of(row, "mentee"),
            mentor=AdminSessionDrawerPartyRead.of(row, "mentor"),
            topic=row["topic"],
            booking_message=row["booking_message"],
            answers=[SessionAnswerRead.from_row(answer) for answer in answers],
            measured_minutes=row["measured_minutes"],
            events=[AdminSessionEventRead(**event) for event in row["events"]],
        )
