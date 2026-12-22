"""The admin Mentors page: summary cards, tab rows and one mentor's drawer
(Admin PRD, 2026-10-26; decision 297).

Admin-only, like `schemas/admin.py`. The drawer reuses the shapes `/me` and the
public profile already publish for the same facts (education, help areas,
weekly hours), so one client mapper reads them everywhere.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Self
from uuid import UUID

from pydantic import BaseModel, Field

from app.api.schemas.availability import AvailabilityRuleRead
from app.api.schemas.common import CoverArtField, CoverRead, Handle, LinkedInRead
from app.api.schemas.profile import EducationRead, LookupRef
from app.domain.admin_mentors import (
    AdminMentorTab,
    BookingOutcome,
    PausedBy,
    ShowUpTier,
    booking_outcome,
    show_up_tier,
    waiting_days,
)
from app.domain.analytics_reliability import Reliability
from app.domain.enums import CoverColor, PauseReason, SessionStatus


class AdminTabCountsRead(BaseModel):
    """How many mentors each tab holds."""

    applications: int
    approved: int
    paused: int
    not_approved: int


class AdminMentorsSummaryRead(BaseModel):
    """The three summary cards, the tab counts and the nav badge."""

    counts: AdminTabCountsRead
    applications_longest_wait_days: int | None = Field(
        description="Whole days the oldest waiting application has waited; null with none."
    )
    approved_average_show_up: int | None = Field(
        description=(
            "The mean show-up rate of approved, listed mentors who have one, as a "
            "whole percent rounded half up; null when none has a rate."
        )
    )
    at_risk: int = Field(
        description="Approved, listed mentors whose show-up tier is `at_risk` (under 50%)."
    )

    @classmethod
    def of(cls, summary: dict[str, Any], now: dt.datetime) -> AdminMentorsSummaryRead:
        return cls(
            counts=AdminTabCountsRead(**summary["counts"]),
            applications_longest_wait_days=waiting_days(summary["oldest_submitted_at"], now),
            approved_average_show_up=summary["approved_average_show_up"],
            at_risk=summary["at_risk"],
        )


class AdminSchoolRead(BaseModel):
    """The school that represents a mentor: their highest degree's."""

    name: str
    country: str | None = None


class _AdminMentorBase(BaseModel):
    """What a row and the drawer both carry."""

    user_id: UUID
    handle: Handle
    first_name: str | None
    last_name: str | None
    email: str
    avatar_url: str | None
    cover_color: CoverColor | None
    cover_art: CoverArtField
    submitted_at: dt.datetime | None = Field(
        description="When they submitted the application; null for a migrated mentor."
    )
    waiting_days: int | None = Field(
        description="Whole UTC days since `submitted_at`, while the application waits."
    )
    approved_at: dt.datetime | None = Field(description="While approved: when.")
    decided_at: dt.datetime | None = Field(description="While declined: when.")
    decline_reason: str | None = Field(description="While declined: the comment sent.")
    paused_at: dt.datetime | None = Field(description="While paused: when they were unlisted.")
    paused_by: PausedBy | None = Field(description="While paused: an admin or the mentor.")
    paused_reason: str | None = Field(
        description="An admin's pause reason, for admins only; null for a mentor's own pause."
    )
    # Optional in the spec: added to rows clients already read (decision 390).
    mentor_pause_reason: PauseReason | None = Field(
        default=None,
        description="While the mentor paused themselves: the reason they chose, or null.",
    )
    mentor_pause_note: str | None = Field(
        default=None,
        description="While the mentor paused themselves: their note, or null.",
    )
    return_on: dt.date | None = Field(
        default=None,
        description=(
            "While the mentor paused themselves: the date they expect to be back, "
            "in their own zone, or null for not sure yet."
        ),
    )

    @staticmethod
    def common(row: dict[str, Any], now: dt.datetime) -> dict[str, Any]:
        waiting = row["tab"] == AdminMentorTab.APPLICATIONS
        return {
            "user_id": row["user_id"],
            "handle": row["handle"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "email": row["email"],
            "avatar_url": row["avatar_url"],
            **CoverRead.cover_of(row["cover_color"], row["cover_art"]),
            "submitted_at": row["submitted_at"],
            "waiting_days": waiting_days(row["submitted_at"], now) if waiting else None,
            "approved_at": row["approved_at"],
            "decided_at": row["decided_at"],
            "decline_reason": row["decline_reason"],
            "paused_at": row["paused_at"],
            "paused_by": row["paused_by"],
            "paused_reason": row["paused_reason"],
            "mentor_pause_reason": row["mentor_pause_reason"],
            "mentor_pause_note": row["mentor_pause_note"],
            "return_on": row["return_on"],
        }


class AdminMentorRowRead(_AdminMentorBase):
    """One mentor in a tab. Fields that do not apply to the tab are null."""

    first_school: AdminSchoolRead | None
    completed_sessions: int
    upcoming_sessions: int
    show_up_rate: int | None = Field(description="Whole percent; null with nothing settled.")
    show_up_tier: ShowUpTier | None

    @classmethod
    def from_row(cls, row: dict[str, Any], now: dt.datetime) -> AdminMentorRowRead:
        return cls(
            **cls.common(row, now),
            first_school=(
                AdminSchoolRead(name=row["school_name"], country=row["school_country"])
                if row["school_name"] is not None
                else None
            ),
            completed_sessions=row["completed_sessions"],
            upcoming_sessions=row["upcoming_sessions"],
            show_up_rate=row["show_up_rate"],
            show_up_tier=show_up_tier(row["show_up_rate"]),
        )


class ReliabilityRead(BaseModel):
    """Of the sessions a mentor could keep or miss, how many they kept
    (decision 385). New-app sessions only, and only where the mentor's part is
    known: an absence counts only when the video provider saw the room."""

    score: float | None = Field(
        description="`kept` over `kept` and `missed`, a percentage to one decimal; null under 5."
    )
    kept: int = Field(description="Completed, or only the mentee was absent.")
    missed: int = Field(
        description=(
            "The mentor absent where the provider saw the room, a late cancel by "
            "the mentor (inside the mentee refund window), or a request never answered. "
            "The sum of `mentor_absent`, `late_cancel` and `expired`."
        )
    )
    mentor_absent: int | None = Field(
        default=None, description="Missed: absent where the video provider saw the room."
    )
    late_cancel: int | None = Field(
        default=None,
        description="Missed: cancelled by the mentor inside the mentee refund window.",
    )
    expired: int | None = Field(
        default=None, description="Missed: a request the mentor never answered."
    )

    @classmethod
    def of(cls, reliability: Reliability) -> ReliabilityRead:
        return cls(
            score=reliability.score,
            kept=reliability.kept,
            missed=reliability.missed,
            mentor_absent=reliability.mentor_absent,
            late_cancel=reliability.late_cancel,
            expired=reliability.expired,
        )


class AdminMentorStatsRead(BaseModel):
    """The drawer's figures, all time."""

    completed: int
    upcoming: int
    missed_by_mentor: int
    show_up_rate: int | None
    show_up_tier: ShowUpTier | None
    reliability: ReliabilityRead | None = Field(
        default=None, description="Decision 385's reliability. Always sent."
    )


class AdminRecentBookingRead(BaseModel):
    """One of the mentor's five latest booked sessions."""

    id: UUID
    starts_at: dt.datetime
    mentee_first_name: str | None = Field(description="Null when the mentee left.")
    mentee_last_name: str | None
    outcome: BookingOutcome


class AdminPausedRead(BaseModel):
    """Why an approved mentor is off Explore."""

    at: dt.datetime | None
    by: PausedBy
    reason: str | None = Field(description="An admin's reason; null for the mentor's own pause.")
    # Optional in the spec: added to `paused`, which clients already read (decision 390).
    mentor_reason: PauseReason | None = Field(
        default=None, description="The mentor's own reason for pausing, or null."
    )
    mentor_note: str | None = Field(default=None, description="The mentor's note, or null.")
    return_on: dt.date | None = Field(
        default=None, description="The mentor's return date, or null for not sure yet."
    )


class AdminDecisionRead(BaseModel):
    """The approval or decline that stands, from its own status event
    (decision 350): one shape for every admin decision."""

    at: dt.datetime | None = Field(
        description="When it was decided; null when no event records it (the legacy app's)."
    )
    # Optional in the spec: added to `declined`, which clients already read.
    by: UUID | None = Field(
        default=None,
        description="The deciding admin; null for a decision the legacy app made.",
    )
    message: str | None = Field(
        default=None,
        description=(
            "The note the deciding admin left the mentor, or null. Emailed when the "
            "decision changed the approval; a repeated decision's note is recorded, "
            "not emailed."
        ),
    )


class AdminDeclinedRead(AdminDecisionRead):
    """The decline that stands. `reason` is `message` under its old name."""

    # Still required, as it always was, so no client's type of it changes.
    reason: str | None = Field(
        description="**Deprecated**: the same as `message`, kept for older clients.",
        json_schema_extra={"deprecated": True},
    )

    @classmethod
    def of(cls, *, at: dt.datetime | None, by: UUID | None, message: str | None) -> Self:
        return cls(at=at, by=by, message=message, reason=message)


class AdminMentorRead(_AdminMentorBase):
    """One mentor's review drawer."""

    status: AdminMentorTab = Field(description="The tab the mentor is in.")
    linkedin_url: LinkedInRead = None
    timezone: str
    headline: str | None
    about: str | None
    education: list[EducationRead]
    help_areas: list[LookupRef]
    weekly_hours: list[AvailabilityRuleRead]
    stats: AdminMentorStatsRead
    recent_bookings: list[AdminRecentBookingRead]
    paused: AdminPausedRead | None
    approved: AdminDecisionRead | None = Field(
        default=None,
        description="While approved (listed or paused): the approval and its note.",
    )
    declined: AdminDeclinedRead | None

    @classmethod
    def from_row(cls, row: dict[str, Any], now: dt.datetime) -> AdminMentorRead:
        return cls(
            **cls.common(row, now),
            status=row["tab"],
            linkedin_url=row["social_linkedin"],
            timezone=row["timezone"],
            headline=row["headline"],
            about=row["about_me"],
            education=[EducationRead.from_row(entry) for entry in row["education"]],
            help_areas=[LookupRef.from_offering(o) for o in row["help_areas"]],
            weekly_hours=[AvailabilityRuleRead.from_row(rule) for rule in row["weekly_hours"]],
            stats=AdminMentorStatsRead(
                completed=row["completed_sessions"],
                upcoming=row["upcoming_sessions"],
                missed_by_mentor=row["missed_by_mentor"],
                show_up_rate=row["show_up_rate"],
                show_up_tier=show_up_tier(row["show_up_rate"]),
                reliability=ReliabilityRead.of(row["reliability"]),
            ),
            recent_bookings=[
                AdminRecentBookingRead(
                    id=booking["id"],
                    starts_at=booking["starts_at"],
                    mentee_first_name=booking["mentee_first_name"],
                    mentee_last_name=booking["mentee_last_name"],
                    outcome=booking_outcome(
                        SessionStatus(booking["status"]),
                        starts_at=booking["starts_at"],
                        now=now,
                        mentor_missed=booking["mentor_missed"],
                        mentee_missed=booking["mentee_missed"],
                    ),
                )
                for booking in row["recent_bookings"]
            ],
            paused=(
                AdminPausedRead(
                    at=row["paused_at"],
                    by=row["paused_by"],
                    reason=row["paused_reason"],
                    mentor_reason=row["mentor_pause_reason"],
                    mentor_note=row["mentor_pause_note"],
                    return_on=row["return_on"],
                )
                if row["paused_by"] is not None
                else None
            ),
            approved=(
                AdminDecisionRead(
                    at=row["approved_at"], by=row["approved_by"], message=row["approval_note"]
                )
                if row["is_approved"]
                else None
            ),
            declined=(
                AdminDeclinedRead.of(
                    at=row["decided_at"], by=row["declined_by"], message=row["decline_reason"]
                )
                if row["tab"] == AdminMentorTab.NOT_APPROVED
                else None
            ),
        )
