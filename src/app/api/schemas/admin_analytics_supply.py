"""The admin Analytics Supply tab's response (PRD 31 PR 3, decisions 324 and
386), split from `admin_analytics` by area."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.api.schemas.admin_analytics import AlertRead, QuarterRead, SectionRead, WindowRead
from app.domain.analytics import Alert, Period, SupplyPlace, SupplyTab
from app.domain.analytics_mentors import MentorSupply


class SupplyCohortRead(BaseModel):
    """Mentor applications submitted in the window, by where they stand now."""

    applied: int = Field(description="Submitted in the window.")
    approved: int = Field(description="Of those, approved now.")
    listed: int = Field(description="Of those, approved and listed now.")
    bookable: int = Field(description="Of those, taking bookings now.")


class SupplyPlaceRead(BaseModel):
    """A country or school mentees aim for, and the mentors who can take them."""

    key: str = Field(description="The country's ISO code, or the school's id.")
    name: str
    mentees: int = Field(description="Mentees aiming for it now.")
    bookable_mentors: int = Field(description="Mentors taking bookings who cover it now.")

    @classmethod
    def of(cls, place: SupplyPlace) -> SupplyPlaceRead:
        return cls(
            key=place.key,
            name=place.name,
            mentees=place.mentees,
            bookable_mentors=place.bookable_mentors,
        )


_PLACES = (
    "Only places with at least one mentee, at most five: those with no bookable "
    "mentor first (by name), then most mentees per mentor, then by name. Now, "
    "whatever the window."
)


class ActiveQuarterRead(QuarterRead):
    """Active mentors so far in the quarter holding the window's last day."""

    active: int = Field(
        description="Mentors with a completed session from `first` through the window's last day."
    )
    target: int | None = Field(
        description=(
            "The strategy's active mentors for the quarter (2027: 25, 40, 60, 80); "
            "null without one."
        )
    )
    reached: bool | None = Field(description="`active` is at least `target`; null without one.")


class SupplyMentorsRead(BaseModel):
    """Who delivered in the window, and who could have (decision 386)."""

    active: int = Field(
        description=(
            "Mentors with at least one completed session starting in the window, each counted once."
        )
    )
    approved: int = Field(description="Approved mentors now, listed or not.")
    bookable: int = Field(description="Mentors taking bookings now.")
    sessions_per_mentor: float | None = Field(
        description="Completed sessions over `active`, one decimal; null with none active."
    )
    top_share: float | None = Field(
        description=(
            "The ten mentors with the most minutes' share of all minutes delivered "
            "in the window, a percentage to one decimal; null with no minutes."
        )
    )
    quarter: ActiveQuarterRead
    active_previous: int | None = Field(
        default=None,
        description="`active` over the previous period of the same length; null when not compared.",
    )
    top_share_previous: float | None = Field(
        default=None,
        description=(
            "`top_share` over the previous period of the same length; null when not "
            "compared or with no minutes then. Lower is better."
        ),
    )

    @classmethod
    def of(cls, mentors: MentorSupply) -> SupplyMentorsRead:
        quarter = mentors.quarter
        return cls(
            active=mentors.active,
            approved=mentors.approved,
            bookable=mentors.bookable,
            sessions_per_mentor=mentors.sessions_per_mentor,
            top_share=mentors.top_share,
            active_previous=mentors.active_previous,
            top_share_previous=mentors.top_share_previous,
            quarter=ActiveQuarterRead(
                label=quarter.quarter.label,
                first=quarter.quarter.first,
                last=quarter.quarter.last,
                active=quarter.active,
                target=quarter.target,
                reached=quarter.reached,
            ),
        )


class AnalyticsSupplyRead(SectionRead):
    """The Supply tab."""

    cohort: SupplyCohortRead = Field(
        description=(
            "Mentor applications submitted in the window (profile and account not "
            "deleted), and how many of them are approved, listed and taking bookings now."
        )
    )
    median_review_days: float | None = Field(
        description=(
            "For approvals and declines made in the window: the median days from the "
            "application's submission to the decision, one decimal. Null with none."
        )
    )
    unlisted: int = Field(
        description=(
            "Mentors unlisted in the window: paused by themselves or an admin. An "
            "unlisting that comes with a decline or a deleted account is not counted."
        )
    )
    by_country: list[SupplyPlaceRead] = Field(
        description=(
            "Goal countries: mentees aiming for each, and bookable mentors who guide it. " + _PLACES
        )
    )
    by_school: list[SupplyPlaceRead] = Field(
        description=(
            "Goal schools in the catalogue: mentees aiming for each, and bookable "
            "mentors who studied there. " + _PLACES
        )
    )
    by_help_area: list[SupplyPlaceRead] | None = Field(
        default=None,
        description=(
            "Help areas (`key` is the service offering's slug): mentees who need "
            "each, and bookable mentors who offer it. Every area with a mentee, "
            "ordered as `by_country`. Now, whatever the window. Always sent "
            "(decision 386)."
        ),
    )
    mentors: SupplyMentorsRead | None = Field(
        default=None, description="Delivering mentors (decision 386). Always sent."
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: SupplyTab) -> AnalyticsSupplyRead:
        cohort = tab.cohort
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            cohort=SupplyCohortRead(
                applied=cohort.applied,
                approved=cohort.approved,
                listed=cohort.listed,
                bookable=cohort.bookable,
            ),
            median_review_days=tab.median_review_days,
            unlisted=tab.unlisted,
            by_country=[SupplyPlaceRead.of(place) for place in tab.by_country],
            by_school=[SupplyPlaceRead.of(place) for place in tab.by_school],
            by_help_area=[SupplyPlaceRead.of(place) for place in tab.by_help_area],
            mentors=SupplyMentorsRead.of(tab.mentors),
        )
