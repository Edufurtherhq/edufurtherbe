"""The admin Analytics page's responses (PRD 31, decision 324).

Shapes agreed with the frontend (edufurtherfe-76, 2026-11-09). Every section
carries `window` and `alerts`; a rate is a percentage 0-100 with one decimal,
a count an integer, and a figure that compares is a `Metric`.
"""

from __future__ import annotations

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict, Field

from app.domain.analytics import (
    CREDIT_GROUPS,
    DEFAULT_TZ,
    ActiveMembers,
    ActiveMetrics,
    ActivePoint,
    Alert,
    AlertKey,
    AnalyticsTab,
    CreditFigures,
    CreditGroup,
    CreditsTab,
    FeatureKey,
    GrowthTab,
    Metric,
    OverviewTab,
    Period,
    SeriesUnit,
    SessionsTab,
    SignupChannel,
    SignupSource,
    StageKey,
    SupplyPlace,
    SupplyTab,
    WeeklyActive,
)
from app.domain.analytics_behaviour import (
    MEDIAN_MIN_PEOPLE,
    BehaviourTab,
    FunnelName,
    FunnelTab,
)
from app.domain.analytics_delivery import Delivery
from app.domain.analytics_mentors import MentorSupply
from app.domain.analytics_minutes import Minutes
from app.domain.enums import (
    FunnelFigureUnit,
    FunnelLayer,
    MissedReason,
    PrimaryRole,
    ProfileViewSource,
)


class WindowRead(BaseModel):
    """The window read, and the previous period it compares with: dates in
    `tz`, both ends inclusive."""

    model_config = ConfigDict(populate_by_name=True, serialize_by_alias=True)

    from_: date = Field(alias="from")
    to: date
    previous_from: date
    previous_to: date
    tz: str = Field(
        default=DEFAULT_TZ,
        description=(
            "The IANA time zone every date and day boundary here was read in: the "
            "request's `tz`, or `UTC` when none was sent."
        ),
        examples=["Africa/Lagos"],
    )

    @classmethod
    def of(cls, period: Period) -> WindowRead:
        before = period.previous()
        return cls.model_validate(
            {
                "from": period.first,
                "to": period.last,
                "previous_from": before.first,
                "previous_to": before.last,
                "tz": period.tz,
            }
        )


class AlertLinkRead(BaseModel):
    """Where the banner's link goes: a tab, and on Behaviour a funnel and its
    breakdown."""

    tab: AnalyticsTab
    funnel: str | None = None
    by: str | None = None


class AlertRead(BaseModel):
    """One PRD 30 alert that is firing. `title` and `body` are plain text."""

    key: AlertKey
    title: str
    body: str
    link: AlertLinkRead | None
    raised_at: datetime

    @classmethod
    def of(cls, alert: Alert) -> AlertRead:
        link = alert.link
        return cls(
            key=alert.key,
            title=alert.title,
            body=alert.body,
            link=None
            if link is None
            else AlertLinkRead(tab=link.tab, funnel=link.funnel, by=link.by),
            raised_at=alert.raised_at,
        )


class SectionRead(BaseModel):
    """What every section response carries."""

    window: WindowRead
    alerts: list[AlertRead] = Field(description="Alerts firing now, newest first.")


class CreditFiguresRead(BaseModel):
    granted: int
    spent: int
    refunded: int
    expired: int

    @classmethod
    def of(cls, figures: CreditFigures) -> CreditFiguresRead:
        return cls(
            granted=figures.granted,
            spent=figures.spent,
            refunded=figures.refunded,
            expired=figures.expired,
        )


class CreditSourceRead(CreditFiguresRead):
    source: CreditGroup


class AnalyticsCreditsRead(SectionRead):
    """The Credits tab."""

    flow: CreditFiguresRead = Field(
        description=(
            "Credits in the window: `granted` (refunds left out), `spent` on bookings, "
            "`refunded`, and `expired` unused."
        )
    )
    by_source: list[CreditSourceRead] = Field(
        description=(
            "One row per source, always all five in this order: `monthly` (the 1st's "
            "grant), `level_up` (a mid-month rise: finishing onboarding or a qualifying "
            "invite), `admin`, `refund` (its `granted` is credits given back) and "
            "`carried_over` (the old app's balances, starter and invite credits). "
            "`spent` and `expired` come from lots of that source; `refunded` counts "
            "refunds of bookings that source paid for."
        )
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: CreditsTab) -> AnalyticsCreditsRead:
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            flow=CreditFiguresRead.of(tab.flow),
            by_source=[
                CreditSourceRead(
                    source=group, **CreditFiguresRead.of(tab.by_source[group]).model_dump()
                )
                for group in CREDIT_GROUPS
            ],
        )


class MetricRead(BaseModel):
    """A figure and the same measure over the previous period. `previous` is
    null when `compare=false`, and for a figure that exists only now."""

    value: int | float | None
    previous: int | float | None

    @classmethod
    def of(cls, metric: Metric) -> MetricRead:
        return cls(value=metric.value, previous=metric.previous)


class SeriesPointRead(BaseModel):
    start: date = Field(description="The bucket's first day.")
    value: int
    previous: int | None


class NorthStarRead(BaseModel):
    completed: MetricRead
    unit: SeriesUnit = Field(
        description="`day` for a window of 14 days or less, else `week` (7-day buckets)."
    )
    series: list[SeriesPointRead] = Field(
        description=(
            "Completed sessions per bucket, oldest first: days, or 7 days counted from "
            "the window's first day (the last may be shorter). `previous` is the same "
            "bucket of the previous period."
        )
    )


_PACE = {
    "target": "Minutes to deliver over the whole span; null for a year with no targets.",
    "delivered": "Minutes delivered from its first day through the window's last day.",
    "expected_by_now": (
        "Where the plan expects to be by the window's last day; null without a target. "
        "A quarter: its target pro rata by whole days, rounded down. A year: every "
        "earlier quarter's whole target plus this quarter's figure (the plan is "
        "back-loaded)."
    ),
    "on_pace": "`delivered` is at least `expected_by_now`; null without a target.",
}


class PaceRead(BaseModel):
    target: int | None = Field(description=_PACE["target"])
    delivered: int = Field(description=_PACE["delivered"])
    expected_by_now: int | None = Field(description=_PACE["expected_by_now"])
    on_pace: bool | None = Field(description=_PACE["on_pace"])


class QuarterRead(BaseModel):
    """The calendar quarter holding the window's last day, in the viewer's zone."""

    label: str = Field(description="`YYYY-Qn`, e.g. `2027-Q1`.")
    first: date
    last: date


class QuarterPaceRead(PaceRead, QuarterRead):
    """The calendar quarter holding the window's last day, in the viewer's zone."""


class YearPaceRead(PaceRead):
    """The calendar year holding the window's last day, in the viewer's zone."""

    year: int


class MinutesRead(BaseModel):
    """Minutes delivered, the lead number (decision 383): each completed
    session's longer of booked and measured minutes (decision 281), over the
    sessions `north_star.completed` counts. Targets exist for 2027 only."""

    delivered: MetricRead
    series: list[SeriesPointRead] = Field(
        description="Minutes per bucket, on `north_star.series`' buckets, oldest first."
    )
    quarter: QuarterPaceRead
    year: YearPaceRead

    @classmethod
    def of(cls, minutes: Minutes) -> MinutesRead:
        quarter = minutes.quarter.quarter
        q, y = minutes.quarter.pace, minutes.year.pace
        return cls(
            delivered=MetricRead.of(minutes.delivered),
            series=[
                SeriesPointRead(start=p.start, value=p.value, previous=p.previous)
                for p in minutes.series
            ],
            quarter=QuarterPaceRead(
                label=quarter.label,
                first=quarter.first,
                last=quarter.last,
                target=q.target,
                delivered=q.delivered,
                expected_by_now=q.expected_by_now,
                on_pace=q.on_pace,
            ),
            year=YearPaceRead(
                year=minutes.year.year,
                target=y.target,
                delivered=y.delivered,
                expected_by_now=y.expected_by_now,
                on_pace=y.on_pace,
            ),
        )


class SubTracksRead(BaseModel):
    unique_mentees: MetricRead
    mentors_delivered: MetricRead
    sessions_per_mentee: MetricRead
    weekly_active_users: MetricRead | None = Field(
        default=None,
        description=(
            "Distinct people, internal accounts left out, who made a signed-in request "
            "in the 7 days ending with the window's last day (decision 342). Days are "
            "UTC dates. `previous` ends with the previous period's last day. Counted "
            "from deploy on: nothing before it is known."
        ),
    )
    monthly_active_users: MetricRead | None = Field(
        default=None, description="The same over the 30 days ending with the window's last day."
    )
    stickiness: MetricRead | None = Field(
        default=None,
        description=(
            "Weekly over monthly active users, a percentage with one decimal; "
            "null with nobody active in the 30 days."
        ),
    )


class ActiveRoleRead(BaseModel):
    """`sub_tracks`' three active-user figures, for one primary role."""

    weekly: MetricRead = Field(
        description="As `sub_tracks.weekly_active_users`, for this role only."
    )
    monthly: MetricRead = Field(
        description="As `sub_tracks.monthly_active_users`, for this role only."
    )
    stickiness: MetricRead = Field(
        description="Weekly over monthly for this role; null with nobody in its 30 days."
    )

    @classmethod
    def of(cls, figures: ActiveMetrics) -> ActiveRoleRead:
        return cls(
            weekly=MetricRead.of(figures.weekly),
            monthly=MetricRead.of(figures.monthly),
            stickiness=MetricRead.of(figures.stickiness),
        )


class ActiveByRoleRead(BaseModel):
    """By `primary_role`, as Growth splits sign-ups: the two add up to the
    `sub_tracks` totals."""

    mentee: ActiveRoleRead
    mentor: ActiveRoleRead


#: What a trend point's `value` and `previous` mean, in total or for a role.
_WEEKLY_VALUE = (
    "Weekly active users in the 7 days ending with the bucket's last day. Null when "
    "those days start before `history_from`, the first full day of recorded activity."
)
_WEEKLY_PREVIOUS = (
    "The same for the previous period's matching bucket; null also when `compare=false`."
)


class WeeklyActiveRead(BaseModel):
    value: int | None = Field(description=_WEEKLY_VALUE)
    previous: int | None = Field(description=_WEEKLY_PREVIOUS)

    @classmethod
    def of(cls, weekly: WeeklyActive) -> WeeklyActiveRead:
        return cls(value=weekly.value, previous=weekly.previous)


class ActivePointByRoleRead(BaseModel):
    """The point by `primary_role`, same 7 days and null rule: where the
    point is a number the two add up to it; where it is null, both are."""

    mentee: WeeklyActiveRead
    mentor: WeeklyActiveRead


class ActivePointRead(BaseModel):
    """One trend point. Its fields are its own, not `WeeklyActiveRead`'s, so
    the role pair's `of` cannot be called for a point."""

    start: date = Field(description="The bucket's first day, as on `north_star.series`.")
    value: int | None = Field(description=_WEEKLY_VALUE)
    previous: int | None = Field(description=_WEEKLY_PREVIOUS)
    by_role: ActivePointByRoleRead

    @classmethod
    def of(cls, point: ActivePoint) -> ActivePointRead:
        return cls(
            start=point.start,
            value=point.total.value,
            previous=point.total.previous,
            by_role=ActivePointByRoleRead(
                mentee=WeeklyActiveRead.of(point.by_role[PrimaryRole.MENTEE]),
                mentor=WeeklyActiveRead.of(point.by_role[PrimaryRole.MENTOR]),
            ),
        )


class ActiveMembersRead(BaseModel):
    """Who is active, by role, and the weekly-active trend (decision 343)."""

    by_role: ActiveByRoleRead
    series: list[ActivePointRead] = Field(
        description="On `north_star.series`' points and unit, oldest first."
    )
    history_from: date | None = Field(
        default=None,
        description=(
            "The first full day of recorded activity in this environment (the first "
            "day recorded plus one): `series` is null before it. Null with nothing "
            "recorded yet."
        ),
    )

    @classmethod
    def of(cls, members: ActiveMembers) -> ActiveMembersRead:
        return cls(
            by_role=ActiveByRoleRead(
                mentee=ActiveRoleRead.of(members.by_role[PrimaryRole.MENTEE]),
                mentor=ActiveRoleRead.of(members.by_role[PrimaryRole.MENTOR]),
            ),
            series=[ActivePointRead.of(point) for point in members.series],
            history_from=members.history_from,
        )


class FeatureRead(BaseModel):
    key: FeatureKey
    value: MetricRead | None = Field(
        description="A percentage. Null only for `explore` when PostHog is not answering."
    )
    spark: list[float | None] | None = Field(
        description=(
            "8 points, the window in equal parts; a point with nothing to divide by is "
            "null. Null with `value`, and for `mentor_supply`, which has no history."
        )
    )
    contribution: int | float | None = Field(
        description=(
            "What the feature feeds sessions: `messaging` the % of sessions confirmed "
            "in the window whose two people messaged first; `invites` the invitees "
            "with a completed session; `mentor_activation` the mentors with a "
            "completed session within 30 days of approval; else null."
        )
    )


class AnalyticsOverviewRead(SectionRead):
    """The Overview tab."""

    north_star: NorthStarRead
    sub_tracks: SubTracksRead
    features: list[FeatureRead] = Field(description="Always all seven, in a fixed order.")
    active_members: ActiveMembersRead | None = Field(
        default=None,
        description=(
            "The active-user figures by role, and weekly active users on the North "
            "Star's points (decision 343). Always sent."
        ),
    )
    minutes: MinutesRead | None = Field(
        default=None,
        description=(
            "Minutes delivered and their pace against the quarter's and the year's "
            "targets (decision 383). Always sent."
        ),
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: OverviewTab) -> AnalyticsOverviewRead:
        star = tab.north_star
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            north_star=NorthStarRead(
                completed=MetricRead.of(star.completed),
                unit=star.unit,
                series=[
                    SeriesPointRead(start=p.start, value=p.value, previous=p.previous)
                    for p in star.series
                ],
            ),
            sub_tracks=SubTracksRead(
                unique_mentees=MetricRead.of(tab.sub_tracks.unique_mentees),
                mentors_delivered=MetricRead.of(tab.sub_tracks.mentors_delivered),
                sessions_per_mentee=MetricRead.of(tab.sub_tracks.sessions_per_mentee),
                weekly_active_users=MetricRead.of(tab.sub_tracks.weekly_active_users),
                monthly_active_users=MetricRead.of(tab.sub_tracks.monthly_active_users),
                stickiness=MetricRead.of(tab.sub_tracks.stickiness),
            ),
            features=[
                FeatureRead(
                    key=feature.key,
                    value=None if feature.value is None else MetricRead.of(feature.value),
                    spark=feature.spark,
                    contribution=feature.contribution,
                )
                for feature in tab.features
            ],
            active_members=ActiveMembersRead.of(tab.active_members),
            minutes=MinutesRead.of(tab.minutes),
        )


class SessionKpisRead(BaseModel):
    requests: MetricRead
    acceptance_rate: MetricRead
    median_reply_hours: MetricRead
    show_up_rate: MetricRead
    repeat_booking_rate: MetricRead
    average_rating: MetricRead
    review_rate: MetricRead
    reports: MetricRead


class OutcomesRead(BaseModel):
    requests: int
    completed: int
    cancelled: int
    expired: int
    no_show: int
    declined: int


class TopReasonRead(BaseModel):
    reason: MissedReason
    share: float = Field(description="Its share of the reasons given, as a percentage.")


class GuardrailsRead(BaseModel):
    no_show_rate: MetricRead
    request_expiry_rate: MetricRead
    credit_expiry_rate: MetricRead


class MissedRead(BaseModel):
    """Due sessions that did not happen, each under one reason, by `starts_at`."""

    mentor_absent: MetricRead = Field(description="A no-show the mentor alone missed.")
    mentee_absent: MetricRead = Field(description="A no-show the mentee alone missed.")
    both_absent: MetricRead = Field(description="A no-show both missed.")
    unrecorded: MetricRead = Field(
        description="A no-show neither attendance record says who missed (migrated, or pending)."
    )
    late_cancel_mentor: MetricRead = Field(
        description=(
            "Cancelled by the mentor with less notice than the mentee refund window "
            "(`/me.mentee_cancel_refund_hours`)."
        )
    )
    late_cancel_mentee: MetricRead = Field(
        description="Cancelled by the mentee with less notice than the refund window."
    )
    expired: MetricRead = Field(description="A request the mentor never answered.")


class DeliveryRead(BaseModel):
    """Delivery rate (decision 384): of the sessions due in the window, how many
    happened. Due is completed, a no-show, a late cancel by the mentor or the
    mentee, or an expired request, placed by `starts_at`; a cancel by an admin or
    the system is not due."""

    due: MetricRead
    delivered: MetricRead = Field(description="Completed: `north_star.completed`'s sessions.")
    rate: MetricRead = Field(description="Delivered over due, a percentage; null with none due.")
    missed_target: float | None = Field(
        description=(
            "The highest missed share, a percentage, the strategy sets for the quarter "
            "holding the window's last day (2027: 35, 30, 27, 25); null without one."
        )
    )
    off_target: bool | None = Field(
        description="The missed share is above `missed_target`; null without a target or none due."
    )
    missed: MissedRead

    @classmethod
    def of(cls, delivery: Delivery) -> DeliveryRead:
        return cls(
            due=MetricRead.of(delivery.due),
            delivered=MetricRead.of(delivery.delivered),
            rate=MetricRead.of(delivery.rate),
            missed_target=delivery.missed_target,
            off_target=delivery.off_target,
            missed=MissedRead(**{k: MetricRead.of(v) for k, v in delivery.missed.items()}),
        )


class AnalyticsSessionsRead(SectionRead):
    """The Sessions tab."""

    kpis: SessionKpisRead
    outcomes: OutcomesRead = Field(
        description=(
            "Requests made in the window, and what they became (a moved request by "
            "where its moves ended). Requests still pending or upcoming, and those the "
            "mentee withdrew, are in no bucket, so the buckets can add up to less than "
            "`requests`."
        )
    )
    top_no_show_reason: TopReasonRead | None
    guardrails: GuardrailsRead
    delivery: DeliveryRead | None = Field(
        default=None, description="Delivery rate and who missed (decision 384). Always sent."
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: SessionsTab) -> AnalyticsSessionsRead:
        top = tab.top_no_show_reason
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            kpis=SessionKpisRead(**{k: MetricRead.of(v) for k, v in tab.kpis.items()}),
            outcomes=OutcomesRead(**tab.outcomes),
            top_no_show_reason=None
            if top is None
            else TopReasonRead(reason=top.reason, share=top.share),
            guardrails=GuardrailsRead(**{k: MetricRead.of(v) for k, v in tab.guardrails.items()}),
            delivery=DeliveryRead.of(tab.delivery),
        )


class SignUpsRead(BaseModel):
    all: MetricRead
    mentees: MetricRead
    mentors: MetricRead


class SourceRead(BaseModel):
    key: SignupSource
    members: int
    completed_share: float | None = Field(
        description="The share of these members with a completed session, as a percentage."
    )


class ChannelRead(BaseModel):
    key: SignupChannel
    members: int
    completed_share: float | None = Field(
        description="The share of these members with a completed session, as a percentage."
    )


class TopInviterRead(BaseModel):
    name: str = Field(description="First and last name, joined by a space.")
    joined: int


class InvitesRead(BaseModel):
    invited: int
    joined: int
    qualified: int
    first_booking: int
    first_completed: int
    cost_per_completed: float | None = Field(
        description="Always null: since decision 308 no credit is tied to an invite."
    )
    top_inviter: TopInviterRead | None


class MonthCountRead(BaseModel):
    month: str = Field(description="`YYYY-MM`, a UTC calendar month.")
    count: int


class MigratedRead(BaseModel):
    count: int
    on: date | None = Field(description="Always null: no cutover date is recorded.")


class TopicCountRead(BaseModel):
    key: str = Field(description="The service offering's slug.")
    name: str
    count: int


class StageCountRead(BaseModel):
    key: StageKey
    count: int


class AnalyticsGrowthRead(SectionRead):
    """The Growth tab."""

    signups: SignUpsRead
    by_source: list[SourceRead] = Field(
        description="Always empty until sign-ups record where they came from."
    )
    by_channel: list[ChannelRead] = Field(
        description="Always empty until sign-ups record where they came from."
    )
    invites: InvitesRead
    months: list[MonthCountRead] = Field(
        description="Sign-ups in each of the last 6 UTC months, oldest first, this one included."
    )
    migrated: MigratedRead | None = Field(
        description="Accounts carried over from the old app, all time; null with none."
    )
    completed_total: int
    by_topic: list[TopicCountRead] = Field(
        description="Every service offering, in the platform's order, zeros included."
    )
    by_stage: list[StageCountRead] = Field(
        description="Every application stage in order, then `not_set`, zeros included."
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: GrowthTab) -> AnalyticsGrowthRead:
        cohort, top, moved = tab.invites, tab.invites.top_inviter, tab.migrated
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            signups=SignUpsRead(
                all=MetricRead.of(tab.signups.everyone),
                mentees=MetricRead.of(tab.signups.mentees),
                mentors=MetricRead.of(tab.signups.mentors),
            ),
            by_source=[],
            by_channel=[],
            invites=InvitesRead(
                invited=cohort.invited,
                joined=cohort.joined,
                qualified=cohort.qualified,
                first_booking=cohort.first_booking,
                first_completed=cohort.first_completed,
                cost_per_completed=None,
                top_inviter=None
                if top is None
                else TopInviterRead(name=top.name, joined=top.joined),
            ),
            months=[MonthCountRead(month=m.month, count=m.count) for m in tab.months],
            migrated=None if moved is None else MigratedRead(count=moved.count, on=moved.on),
            completed_total=tab.completed_total,
            by_topic=[TopicCountRead(key=t.key, name=t.name, count=t.count) for t in tab.by_topic],
            by_stage=[StageCountRead(key=s.key, count=s.count) for s in tab.by_stage],
        )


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

    @classmethod
    def of(cls, mentors: MentorSupply) -> SupplyMentorsRead:
        quarter = mentors.quarter
        return cls(
            active=mentors.active,
            approved=mentors.approved,
            bookable=mentors.bookable,
            sessions_per_mentor=mentors.sessions_per_mentor,
            top_share=mentors.top_share,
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


# --- Behaviour (PostHog) -----------------------------------------------------


_MEDIAN_NULL = (
    "This period's only, with no previous. Null when fewer than "
    f"{MEDIAN_MIN_PEOPLE} people made it or nothing tracks the step. With `by`, "
    "it is of the same people as the counts."
)


class FunnelStepRead(BaseModel):
    key: str
    label: str
    value: int | None = Field(description="People who reached it; null when nothing tracks it.")
    previous: int | None = Field(description="The previous period's; null with `compare=false`.")
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    layer: FunnelLayer = Field(
        default=FunnelLayer.PRIMARY,
        description=(
            "The row it is drawn in: `primary`, the funnel's path, or `secondary`, "
            "its outcomes. A funnel with one row has every step `primary`."
        ),
    )
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    median_seconds_from_previous: int | None = Field(
        default=None,
        description=(
            "The median whole seconds from the previous step to this one, of the "
            "people who reached this one. Always null on the first step and on a "
            "`secondary` step. " + _MEDIAN_NULL
        ),
    )


class FunnelFigureRead(BaseModel):
    """A figure shown beside a funnel, for the same people and window."""

    key: str
    label: str = Field(description="Shown verbatim.")
    value: float | None = Field(description="Null with nothing to measure.")
    previous: float | None = Field(
        description="The previous period's; null with `compare=false` or nothing to measure."
    )
    unit: FunnelFigureUnit = Field(
        description="`days`, one decimal, or `percent`, 0-100 with one decimal."
    )


class AnalyticsFunnelRead(SectionRead):
    """One Behaviour funnel."""

    name: FunnelName
    by: str = Field(description="The breakdown read; `all` when none was asked.")
    note: str = Field(description="The funnel's footer note.")
    window_days: int = Field(description="Days a person has from the first step to the last.")
    steps: list[FunnelStepRead] = Field(description="Every step, in order.")
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    figures: list[FunnelFigureRead] = Field(
        default_factory=list,
        description=(
            "Figures beside the funnel, in order; empty for a funnel with none. "
            "`mentor_activation`: `days_to_bookable`, the median days from approval "
            "to the first moment weekly hours and a published session type of their "
            "own stood at the same time, of those who got there; "
            "`calendar_connected`, % of the mentors approved who connected a "
            "calendar before 30 days from approval; `profile_link_shared`, % of the "
            "mentors approved with analytics on who shared their own profile link "
            "within 30 days of approval (PostHog `link_shared` with `own` true, so "
            "counted only since the frontend added that flag), null when none has "
            "analytics on or PostHog does not answer. `mentor_application`: "
            "`median_review_days` (the Supply tab's, for decisions made in the window)."
        ),
    )
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    median_seconds_to_complete: int | None = Field(
        default=None,
        description=(
            "The median whole seconds from the first step to the last `primary` "
            "step, of the people who reached that step. Null when the funnel has no "
            "`primary` step after the first, or nothing tracks the last one yet. " + _MEDIAN_NULL
        ),
    )

    @classmethod
    def of(cls, period: Period, alerts: list[Alert], tab: FunnelTab) -> AnalyticsFunnelRead:
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            name=tab.name,
            by=tab.by,
            note=tab.note,
            window_days=tab.window_days,
            steps=[
                FunnelStepRead(
                    key=step.key,
                    label=step.label,
                    layer=step.layer,
                    value=None if step.count is None else int(step.count.value or 0),
                    previous=None
                    if step.count is None or step.count.previous is None
                    else int(step.count.previous),
                    median_seconds_from_previous=step.median_seconds_from_previous,
                )
                for step in tab.steps
            ],
            median_seconds_to_complete=tab.median_seconds_to_complete,
            figures=[
                FunnelFigureRead(
                    key=f.key,
                    label=f.label,
                    value=f.value.value,
                    previous=f.value.previous,
                    unit=f.unit,
                )
                for f in tab.figures
            ],
        )


class LoginCodesRead(BaseModel):
    attempts: int = Field(description="Log-in codes verified or failed.")
    failed_rate: float | None = Field(description="Failed over attempts, as a percentage.")
    failed_migrated_rate: float | None = Field(description="Migrated users' share of failures, %.")


class SearchRead(BaseModel):
    searches: int
    no_result_rate: float | None = Field(description="Searches with no result, %.")
    profile_views: int = Field(description="Profile views from a search result.")


class SourceShareRead(BaseModel):
    source: ProfileViewSource = Field(
        description="Where the views came from; `other` for the rest."
    )
    share: float | None = Field(description="Its share of profile views, as a percentage.")


class JoiningRead(BaseModel):
    clicked: int
    failed: int
    median_minutes_before: float | None = Field(
        description="Median minutes before the start that Join was clicked; null with none."
    )


class WritingAssistCardRead(BaseModel):
    used: int
    accepted_rate: float | None
    discarded_rate: float | None


class AppCardRead(BaseModel):
    installed: int = Field(
        description=(
            "Devices that first opened the installed app in the window, on every "
            "platform, iPhone included (`pwa_installed`, once per device, since "
            "2026-11-12). Earlier events are Chromium installs only."
        )
    )
    push_allowed_rate: float | None = Field(description="Who allowed push over who was active, %.")


class RouteFailuresRead(BaseModel):
    route: str
    count: int


class AnalyticsBehaviourRead(SectionRead):
    """The Behaviour tab's event cards. Now and for the window only: no `previous`."""

    login: LoginCodesRead
    search: SearchRead
    profile_views_by_source: list[SourceShareRead] = Field(description="Most first.")
    joining: JoiningRead
    writing_assist: WritingAssistCardRead
    app: AppCardRead
    errors_by_screen: list[RouteFailuresRead] = Field(description="Top 3 routes by failures.")
    replays_url: str | None = Field(
        description="This environment's PostHog replays; null if unset."
    )

    @classmethod
    def of(
        cls, period: Period, alerts: list[Alert], tab: BehaviourTab, replays_url: str | None
    ) -> AnalyticsBehaviourRead:
        return cls(
            window=WindowRead.of(period),
            alerts=[AlertRead.of(alert) for alert in alerts],
            login=LoginCodesRead.model_validate(tab.login),
            search=SearchRead.model_validate(tab.search),
            profile_views_by_source=[
                SourceShareRead(source=row.key, share=row.share)
                for row in tab.profile_views_by_source
            ],
            joining=JoiningRead.model_validate(tab.joining),
            writing_assist=WritingAssistCardRead.model_validate(tab.writing_assist),
            app=AppCardRead.model_validate(tab.app),
            errors_by_screen=[
                RouteFailuresRead(route=row.key, count=row.count) for row in tab.errors_by_screen
            ],
            replays_url=replays_url,
        )
