"""Product-analytics reads for admin Analytics (PRD 31 PR 5, decision 331): the
funnels, event cards, Explore card and log-in alert. Pure; event names are PRD 30's
catalogue verbatim. A ``by`` breakdown is a filter from a closed set, never a second funnel.
"""

from __future__ import annotations

import datetime as dt
import itertools
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from types import MappingProxyType
from typing import Literal, get_args

from app.core.errors import AnalyticsWindowError, NotFoundError
from app.domain.analytics import (
    PLATFORM_TZ,
    Alert,
    AlertLink,
    Feature,
    Metric,
    Period,
    compared,
    rate,
    rounded,
    spark_buckets,
)
from app.domain.analytics_events import ENTRY_POINT, AnalyticsEvent
from app.domain.availability import local_day_start
from app.domain.enums import (
    EntryPoint,
    FunnelFigureUnit,
    FunnelLayer,
    PrimaryRole,
    ProfileViewSource,
    SignupSource,
)
from app.domain.mentor_stats import Window

FunnelName = Literal[
    "signup", "booking", "mentee_activation", "mentor_activation", "mentor_application"
]
FUNNEL_NAMES: tuple[FunnelName, ...] = get_args(FunnelName)

#: Every funnel offers everyone; this is that option's key.
EVERYONE = "all"


@dataclass(frozen=True, slots=True)
class Match:
    """One property condition: ``key`` equals ``value``, or with ``value``
    ``None``, ``key`` is set at all. ``on`` says whose property it is."""

    key: str
    value: str | None = None
    on: Literal["event", "person"] = "event"
    #: The condition fails instead: a missing property is not ``value``.
    negate: bool = False


@dataclass(frozen=True, slots=True)
class Step:
    """A funnel step: any of ``events`` (all of ``where`` holding). With no
    event, nothing tracks the step yet and its count is ``None``, unless the
    funnel is counted from the database. ``layer`` is the row it is drawn in."""

    key: str
    label: str
    events: tuple[str, ...]
    where: tuple[Match, ...] = ()
    layer: FunnelLayer = FunnelLayer.PRIMARY


@dataclass(frozen=True, slots=True)
class Breakdown:
    """What one ``by`` option narrows: the people counted (``step`` ``None``,
    person properties) or the first step's events."""

    matches: tuple[Match, ...] = ()
    step: int | None = None


@dataclass(frozen=True, slots=True)
class Funnel:
    name: FunnelName
    steps: tuple[Step, ...]
    #: How long a person has from the first step to the last.
    window_days: int
    note: str
    #: Who is counted at all, whatever ``by``.
    people: tuple[Match, ...] = ()
    by: Mapping[str, Breakdown] = field(
        default_factory=lambda: MappingProxyType({EVERYONE: Breakdown()})
    )
    #: Counted from this app's database, not PostHog (decision 338).
    in_database: bool = False

    def __post_init__(self) -> None:
        # Each step is timed from the one before it (decision 351), so the
        # outcomes trail the path: a path step after an outcome would be
        # timed from the outcome.
        layers = [step.layer for step in self.steps]
        if layers != sorted(layers, key=lambda layer: layer is FunnelLayer.SECONDARY):
            raise ValueError(f"{self.name}: a primary step follows a secondary one")

    @property
    def tracked(self) -> tuple[Step, ...]:
        """The steps the vendor is asked about: those with an event, which
        are always a leading run (an untracked step is only ever last). A
        funnel counted from the database names no event, so has none."""
        return tuple(step for step in self.steps if step.events)


# The event names, verbatim from PRD 30's catalogue.
SIGNUP_STARTED = "signup_started"
LOGIN_VERIFIED, LOGIN_FAILED = "login_code_verified", "login_code_failed"
CODE_VERIFIED = (LOGIN_VERIFIED, "google_oauth_completed")
ONBOARDING_COMPLETED = "onboarding_completed"
#: The server's own events, by the names it sends them under.
BOOKING_REQUESTED = AnalyticsEvent.BOOKING_REQUESTED.value
SESSION_COMPLETED = AnalyticsEvent.SESSION_COMPLETED.value
MENTOR_LISTED = AnalyticsEvent.MENTOR_LISTED.value
#: The mentor's side of a request and a completion (decision 337).
BOOKING_RECEIVED = AnalyticsEvent.BOOKING_RECEIVED.value
SESSION_DELIVERED = AnalyticsEvent.SESSION_DELIVERED.value
SEARCH = "mentor_search_performed"
PROFILE_VIEWED = "mentor_profile_viewed"
BOOKING_STARTED = "booking_started"
#: The client's share of a link, and the kind a mentor's own profile is.
LINK_SHARED, MENTOR_PROFILE_LINK = "link_shared", "mentor_profile"
JOIN_CLICKED, JOIN_FAILED = "session_join_clicked", "session_join_failed"
WRITING_ASSIST = "writing_assist_used"
#: `pwa_installed`: the client sends it once per device, on the first launch
#: in standalone mode (`method: standalone_launch`), on every platform. Before
#: 2026-11-12 it was the browser's `appinstalled`, which only Chromium fires.
APP_INSTALLED, PUSH_ALLOWED = "pwa_installed", "push_permission_granted"
REQUEST_FAILED = "request_failed"
#: A mentor's setup and adoption, and a message, as the client sends them.
AVAILABILITY_SET, SESSION_TYPE_CREATED = "availability_set", "session_type_created"
CALENDAR_CONNECTED, MESSAGE_SENT = "calendar_connected", "message_sent"
#: `link_shared.kind` for an invite link.
INVITE_LINK = "invite"
#: The year-end wraps (decision 379): the client's events, then the server's
#: two letter outcomes. Every one carries `edition`.
WRAP_ENTRY_VIEWED, WRAP_LETTER_OPENED = "wrap_entry_viewed", "wrap_letter_opened"
WRAP_SCENE_VIEWED, WRAP_QUIZ_ANSWERED = "wrap_scene_viewed", "wrap_quiz_answered"
WRAP_LETTER_DOWNLOADED, WRAP_POST_COPIED = "wrap_letter_downloaded", "wrap_post_copied"
WRAP_CAROUSEL_DOWNLOADED = "wrap_carousel_downloaded"
WRAP_PLATFORM_VIEWED, WRAP_PLATFORM_SHARED = "wrap_platform_viewed", "wrap_platform_shared"
WRAP_GOALS_SET = AnalyticsEvent.WRAP_GOALS_SET.value
WRAP_LETTER_SEALED = AnalyticsEvent.WRAP_LETTER_SEALED.value

# The property names the funnels and dashboards filter or break down by.
ROLE, SIGNUP_SOURCE, SIGNUP_CHANNEL = "role", "signup_source", "signup_channel"
ROUTE, KIND, OWN = "route", "kind", "own"
EDITION, ENTRY, SCENE_KEY, CORRECT = "edition", "entry", "scene_key", "correct"
SURFACE, METHOD = "surface", "method"

#: The server's `booking_requested` carries the session; the client's does
#: not. A funnel's request step is the server's, so an ad blocker cannot drop it.
FROM_SERVER = Match("session_id")

_ROLE = {role.value: Breakdown((Match(ROLE, role.value, on="person"),)) for role in PrimaryRole}


def _sources(*sources: SignupSource) -> dict[str, Breakdown]:
    return {s.value: Breakdown((Match(SIGNUP_SOURCE, s.value, on="person"),)) for s in sources}


def _everyone(options: Mapping[str, Breakdown]) -> Mapping[str, Breakdown]:
    return MappingProxyType({EVERYONE: Breakdown(), **options})


#: A new mentee: not a migrated account logging in again.
_NEW_MENTEE = (
    Match(ROLE, PrimaryRole.MENTEE.value, on="person"),
    Match("is_migrated", "true", on="person", negate=True),
)
#: The row a funnel draws its outcomes in, beside the path.
_OUTCOME = FunnelLayer.SECONDARY
#: How long from approval a mentor's first booking and session count: the
#: activation funnel's outcomes and Overview's contribution alike.
MENTOR_ACTIVATED_WITHIN = dt.timedelta(days=30)
#: How long a new mentee has to reach a completed session. One span, two
#: anchors kept on purpose: the funnel counts from onboarding (founder,
#: decision 338), Overview's mentee activation from sign-up (an existing metric).
MENTEE_ACTIVATED_WITHIN = dt.timedelta(days=14)
#: How long a new mentee has to ask for a first session (decision 387): every
#: mentee who booked since the cutover did so inside the first week.
MENTEE_BOOKED_WITHIN = dt.timedelta(days=7)

FUNNELS: Mapping[FunnelName, Funnel] = MappingProxyType(
    {
        "signup": Funnel(
            name="signup",
            steps=(
                Step("started", "Started sign-up", (SIGNUP_STARTED,)),
                Step("code_verified", "Code verified", CODE_VERIFIED),
                Step("onboarded", "Onboarding done", (ONBOARDING_COMPLETED,)),
            ),
            # What follows onboarding is each role's activation funnel.
            window_days=30,
            note=(
                "One sign-up funnel for both roles; role and source are breakdowns, "
                "not separate funnels."
            ),
            by=_everyone(
                {
                    **_ROLE,
                    **_sources(
                        SignupSource.INVITE,
                        SignupSource.DIRECT,
                        SignupSource.CAMPAIGN,
                        SignupSource.MIGRATED,
                    ),
                }
            ),
        ),
        "booking": Funnel(
            name="booking",
            steps=(
                Step("started", "Booking started", (BOOKING_STARTED,)),
                *(
                    Step(key, label, ("booking_step_completed",), (Match("step", key),))
                    for key, label in (
                        ("type", "Type picked"),
                        ("time", "Time picked"),
                        ("questions", "Questions done"),
                    )
                ),
                Step("requested", "Requested", (BOOKING_REQUESTED,), (FROM_SERVER,)),
                Step("completed", "Completed", (SESSION_COMPLETED,)),
            ),
            # A request may be for a time up to the 56-day booking window ahead.
            window_days=60,
            note="Requested and Completed come from the server, so ad blockers can't drop them.",
            by=_everyone(
                {p.value: Breakdown((Match(ENTRY_POINT, p.value),), step=0) for p in EntryPoint}
            ),
        ),
        "mentee_activation": Funnel(
            name="mentee_activation",
            steps=(
                Step("onboarded", "Onboarding done", (ONBOARDING_COMPLETED,)),
                Step("first_request", "First request", (BOOKING_REQUESTED,), (FROM_SERVER,)),
                Step(
                    "first_session", "First session (14 days)", (SESSION_COMPLETED,), layer=_OUTCOME
                ),
            ),
            window_days=MENTEE_ACTIVATED_WITHIN.days,
            note="Target window: 14 days from onboarding.",
            people=_NEW_MENTEE,
            by=_everyone(_sources(SignupSource.INVITE, SignupSource.DIRECT)),
        ),
        "mentor_activation": Funnel(
            name="mentor_activation",
            # Counted from the database (`infra/db/analytics_activation.py`),
            # so no step names an event.
            steps=(
                Step("approved", "Approved", ()),
                Step("availability_set", "Availability set", ()),
                Step("session_type_created", "Session created", ()),
                Step("first_booking_received", "First booking (30 days)", (), layer=_OUTCOME),
                Step("first_session_delivered", "First session (30 days)", (), layer=_OUTCOME),
            ),
            window_days=MENTOR_ACTIVATED_WITHIN.days,
            note="Bookable target: 7 days from approval.",
            by=_everyone(_sources(SignupSource.INVITE, SignupSource.DIRECT)),
            in_database=True,
        ),
        "mentor_application": Funnel(
            name="mentor_application",
            steps=(
                Step("started", "Started", ("mentor_application_started",)),
                *(
                    Step(key, label, ("mentor_application_step_completed",), (Match("step", key),))
                    for key, label in (
                        ("about_you", "About you"),
                        ("education", "Education"),
                        ("hours", "Hours"),
                    )
                ),
                Step("submitted", "Submitted", ("mentor_application_submitted",)),
                Step("approved", "Approved", (MENTOR_LISTED,)),
            ),
            window_days=30,
            note="Approved comes from the server.",
        ),
    }
)


def funnel_named(name: str) -> Funnel:
    """The funnel, or `NotFoundError`: an unknown name is no such resource."""
    for key, funnel in FUNNELS.items():
        if key == name:
            return funnel
    raise NotFoundError("no such funnel")


def breakdown_for(funnel: Funnel, by: str | None) -> str:
    """``by`` when the funnel offers it (nothing asked is everyone), else the
    window's `422`, naming the options."""
    asked = EVERYONE if by is None else by
    if asked not in funnel.by:
        message = "must be one of " + ", ".join(funnel.by)
        raise AnalyticsWindowError(message, field_errors=(("/query/by", message),))
    return asked


#: Fewer people than this made a transition: its median is not shown
#: (decision 351), so one or two people never read as a typical time.
MEDIAN_MIN_PEOPLE = 5


@dataclass(frozen=True, slots=True)
class FunnelReading:
    """What the vendor read for each tracked step: the people reaching it and
    the median seconds from the step before, of those who did (``None`` on
    the first step and where the vendor has none)."""

    counts: list[int]
    medians: list[float | None]


@dataclass(frozen=True, slots=True)
class FunnelTimes:
    """A funnel's median seconds before `MEDIAN_MIN_PEOPLE` is applied: per
    step from the one before, and from the first step to `path_end`."""

    from_previous: Sequence[float | None] = ()
    to_complete: float | None = None


def path_end(funnel: Funnel) -> int | None:
    """The index of the funnel's last primary step, when it is counted and is
    not the first: where its time to complete ends. Else ``None``."""
    counted = len(funnel.steps) if funnel.in_database else len(funnel.tracked)
    primary = [i for i, step in enumerate(funnel.steps) if step.layer is FunnelLayer.PRIMARY]
    last = max(primary, default=0)
    return last if 0 < last < counted else None


def shown_median(seconds: float | None, people: int | None) -> int | None:
    """The one rule for every funnel median: whole seconds (`rounded`, halves
    away from zero), or ``None`` with no time or fewer than `MEDIAN_MIN_PEOPLE`
    people."""
    if seconds is None or people is None or people < MEDIAN_MIN_PEOPLE:
        return None
    return int(rounded(seconds, 0) or 0)


def median_times(funnel: Funnel, reached: Sequence[Mapping[str, dt.datetime]]) -> FunnelTimes:
    """A database funnel's times from each person's own steps (step key to
    when they reached it): per step, the median wait from the step before, of
    those who reached both; and from the first step to `path_end`."""
    keys = [step.key for step in funnel.steps]

    def median(start: str, end: str) -> float | None:
        waits = [(r[end] - r[start]).total_seconds() for r in reached if start in r and end in r]
        return statistics.median(waits) if waits else None

    end = path_end(funnel)
    return FunnelTimes(
        from_previous=(None, *(median(a, b) for a, b in itertools.pairwise(keys))),
        to_complete=None if end is None else median(keys[0], keys[end]),
    )


@dataclass(frozen=True, slots=True)
class FunnelStep:
    key: str
    label: str
    count: Metric | None
    layer: FunnelLayer
    #: Whole seconds from the step before, `shown_median`'s (decision 351).
    median_seconds_from_previous: int | None = None


@dataclass(frozen=True, slots=True)
class FunnelFigure:
    """A figure shown beside a funnel (decision 338): ``value.previous`` is
    ``None`` without a compare or without data to compare with."""

    key: str
    label: str
    value: Metric
    unit: FunnelFigureUnit


@dataclass(frozen=True, slots=True)
class FunnelTab:
    name: FunnelName
    by: str
    note: str
    window_days: int
    steps: list[FunnelStep]
    figures: list[FunnelFigure] = field(default_factory=list)
    #: Whole seconds from the first step to `path_end`, `shown_median`'s.
    median_seconds_to_complete: int | None = None


def funnel_tab(
    funnel: Funnel,
    by: str,
    current: Sequence[int],
    previous: Sequence[int] | None,
    figures: Sequence[FunnelFigure] = (),
    times: FunnelTimes | None = None,
) -> FunnelTab:
    """The counted steps, then ``None`` for a step nothing tracks. ``times``
    are the current period's (decision 351): a median shows only on a counted
    primary step after the first, through `shown_median`."""
    times = times or FunnelTimes()

    def people(i: int) -> int | None:
        return current[i] if i < len(current) else None

    steps = []
    for i, step in enumerate(funnel.steps):
        if i < len(current):
            before = previous[i] if previous is not None else None
            count: Metric | None = compared(current[i], before, previous is not None)
        else:
            count = None
        timed = i > 0 and step.layer is FunnelLayer.PRIMARY and i < len(times.from_previous)
        median = shown_median(times.from_previous[i], people(i)) if timed else None
        steps.append(
            FunnelStep(
                key=step.key,
                label=step.label,
                count=count,
                layer=step.layer,
                median_seconds_from_previous=median,
            )
        )
    end = path_end(funnel)
    return FunnelTab(
        name=funnel.name,
        by=by,
        note=funnel.note,
        window_days=funnel.window_days,
        steps=steps,
        figures=list(figures),
        median_seconds_to_complete=None
        if end is None
        else shown_median(times.to_complete, people(end)),
    )


#: Each figure's key, its label (shown verbatim) and its unit.
FIGURES: Mapping[str, tuple[str, FunnelFigureUnit]] = MappingProxyType(
    {
        "days_to_bookable": ("Days to bookable", FunnelFigureUnit.DAYS),
        "calendar_connected": ("Connected a calendar (of approved)", FunnelFigureUnit.PERCENT),
        "profile_link_shared": (
            "Shared their profile link (of approved, with analytics on)",
            FunnelFigureUnit.PERCENT,
        ),
        "median_review_days": ("Median days in review", FunnelFigureUnit.DAYS),
    }
)


def figure(key: str, value: float | None, previous: float | None, compare: bool) -> FunnelFigure:
    """The `FIGURES` entry ``key`` with its value, ``previous`` only with ``compare``."""
    label, unit = FIGURES[key]
    return FunnelFigure(key=key, label=label, value=compared(value, previous, compare), unit=unit)


# --- Event cards -------------------------------------------------------------

#: `mentor_profile_viewed.source` when the view came from a search result.
FROM_SEARCH = ProfileViewSource.EXPLORE.value
#: `writing_assist_used.outcome` values the card shows.
ACCEPTED, DISCARDED = "accepted", "discarded"
#: The Errors by screen card's length.
TOP_ROUTES = 3


@dataclass(frozen=True, slots=True)
class LoginCodes:
    """Log-in attempts (codes verified or failed) and the failures, all and
    those of migrated users."""

    attempts: int
    failed: int
    failed_migrated: int


@dataclass(frozen=True, slots=True)
class Counted:
    key: str
    count: int


@dataclass(frozen=True, slots=True)
class BehaviourFigures:
    """What the vendor counted in one window, before any rate."""

    login: LoginCodes
    searches: int
    searches_no_results: int
    profile_views_from_search: int
    profile_views: list[Counted]
    #: Every profile view, those in no row shown included.
    profile_views_total: int
    join_clicked: int
    join_failed: int
    median_minutes_from_start: float | None
    assist_used: int
    assist_accepted: int
    assist_discarded: int
    app_installed: int
    push_allowed_people: int
    active_people: int
    errors: list[Counted]


@dataclass(frozen=True, slots=True)
class Share:
    key: ProfileViewSource
    share: float | None


@dataclass(frozen=True, slots=True)
class BehaviourTab:
    login: dict[str, int | float | None]
    search: dict[str, int | float | None]
    profile_views_by_source: list[Share]
    joining: dict[str, int | float | None]
    writing_assist: dict[str, int | float | None]
    app: dict[str, int | float | None]
    errors_by_screen: list[Counted]


def _by_source(figures: BehaviourFigures) -> list[Share]:
    """Profile views per `ProfileViewSource`, most first: a value outside it,
    blank included, counts as `other`. Shares are of every view."""
    counts: dict[ProfileViewSource, int] = {}
    for row in figures.profile_views:
        try:
            source = ProfileViewSource(row.key)
        except ValueError:
            source = ProfileViewSource.OTHER
        counts[source] = counts.get(source, 0) + row.count
    order = list(ProfileViewSource)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], order.index(item[0])))
    return [Share(key=key, share=rate(n, figures.profile_views_total)) for key, n in ranked]


def behaviour_tab(figures: BehaviourFigures) -> BehaviourTab:
    """The seven cards' rows, rates as percentages (`rate`)."""
    login = figures.login
    return BehaviourTab(
        login={
            "attempts": login.attempts,
            "failed_rate": rate(login.failed, login.attempts),
            "failed_migrated_rate": rate(login.failed_migrated, login.failed),
        },
        search={
            "searches": figures.searches,
            "no_result_rate": rate(figures.searches_no_results, figures.searches),
            "profile_views": figures.profile_views_from_search,
        },
        profile_views_by_source=_by_source(figures),
        joining={
            "clicked": figures.join_clicked,
            "failed": figures.join_failed,
            "median_minutes_before": rounded(figures.median_minutes_from_start),
        },
        writing_assist={
            "used": figures.assist_used,
            "accepted_rate": rate(figures.assist_accepted, figures.assist_used),
            "discarded_rate": rate(figures.assist_discarded, figures.assist_used),
        },
        app={
            "installed": figures.app_installed,
            "push_allowed_rate": rate(figures.push_allowed_people, figures.active_people),
        },
        errors_by_screen=figures.errors[:TOP_ROUTES],
    )


# --- Explore and matching ----------------------------------------------------

#: A search leads to a booking when one is requested this soon after it (PRD 30).
BOOKED_WITHIN = dt.timedelta(days=7)


@dataclass(frozen=True, slots=True)
class Searchers:
    """People who searched in a window, and those of them who then viewed a
    mentor's profile or started a booking in it."""

    searched: int
    led: int


@dataclass(frozen=True, slots=True)
class ExploreFigures:
    """`Searchers` per asked window, in order, and how many searchers of the
    first window requested a booking within `BOOKED_WITHIN` of their first search."""

    per_window: list[Searchers]
    booked: int


def explore_windows(period: Period) -> list[Window]:
    """What the Explore card reads: the window, the previous period, then
    the window's sparkline parts, as every feature card does."""
    current = period.window
    return [current, period.previous().window, *spark_buckets(current)]


def explore_feature(figures: ExploreFigures, compare: bool) -> Feature:
    """The Explore card: searchers who went on to a profile or a booking, over
    searchers; contribution, those who requested one within `BOOKED_WITHIN`."""
    rates = [rate(w.led, w.searched) for w in figures.per_window]
    return Feature(
        key="explore",
        value=compared(rates[0], rates[1], compare),
        spark=rates[2:],
        contribution=figures.booked,
    )


# --- The log-in alert --------------------------------------------------------

#: Failed log-in codes over this share of a day's attempts raise the alert.
LOGIN_FAILED_OVER = Fraction(10, 100)


def _percent(value: float) -> str:
    return f"{value:g}%"


def login_alert(codes: LoginCodes, today: dt.date) -> Alert | None:
    """An alert when more than `LOGIN_FAILED_OVER` of yesterday's (UTC) log-in
    attempts failed, noting when migrated users are most of the failures."""
    if codes.attempts <= 0 or Fraction(codes.failed, codes.attempts) <= LOGIN_FAILED_OVER:
        return None
    # Rounded up to one decimal, so a share just over the line never reads as it.
    share = math.ceil(Fraction(codes.failed * 1000, codes.attempts)) / 10
    body = (
        f"{_percent(share)} of log-in attempts failed yesterday "
        f"(alert at {_percent(float(LOGIN_FAILED_OVER * 100))})."
    )
    if codes.failed_migrated * 2 > codes.failed:
        body += " Most are migrated users."
    return Alert(
        key="login_code_failed",
        title="Log-in codes failing",
        body=body,
        link=AlertLink(tab="funnels", funnel="signup", by=SignupSource.MIGRATED.value),
        raised_at=local_day_start(today, PLATFORM_TZ),
    )
