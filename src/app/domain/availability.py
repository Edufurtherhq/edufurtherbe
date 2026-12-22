"""Recurring availability projected onto real instants.

A mentor declares a **wall-clock** window — "Mondays, 09:00 to 12:00, Lagos" —
which is not an instant and does not become one until a date is named. This
module names the dates and does the conversion, and it is the only place in the
codebase that turns declared availability into UTC.

**RFC 5545 §3.3.5 is the specification**, because it is what every calendar the
mentor already uses implements. It has exactly two rules for the awkward cases:

    a local time occurring twice   -> the FIRST occurrence
    a local time that never occurs -> the offset BEFORE the gap

Python's ``fold=0`` — the default — is precisely this. Nothing here asks for it,
which is why ``test_fold_zero_is_rfc_5545`` pins the equivalence: the wrong
behaviour is one keyword away and would look entirely reasonable.

**Both endpoints resolve independently, so duration is not preserved.** A
09:00-17:00 window contains seven real hours on the day the clocks go forward
and nine on the day they go back, and that is correct — the mentor's day genuinely
is shorter or longer. Preserving the span instead would move the window's end
past the time they declared. A *session* is the opposite case and is stored as a
``timestamptz`` instant precisely so it stays sixty minutes.

**Everything is UTC from here on.** Subtracting exceptions, and later confirmed
sessions and Google free/busy, all happen on the intervals this returns.
Interval arithmetic in local time is how DST bugs are written.

Nothing in this module knows about a viewer, a request, or a database row: the
API returns these instants and the client renders them in whoever's zone is
looking. A local time formatted on the server is what
``12hr-localStartTime-TXT`` was, and it disagrees with the stored time by five
hours on half the legacy rows.
"""

from __future__ import annotations

import datetime as dt
import functools
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from zoneinfo import ZoneInfo, available_timezones

from app.core.config import NOTICE_CEILING_MINUTES, NOTICE_FLOOR_MINUTES, Settings
from app.domain.attendance import session_ends_at
from app.domain.enums import AvailabilityExceptionType

__all__ = [
    "BREAK_AFTER_MINUTES",
    "DEFAULT_BREAK_MINUTES",
    "DEFAULT_DURATION_MINUTES",
    "DEFAULT_MIN_NOTICE_MINUTES",
    "DEFAULT_PROJECTION_DAYS",
    "LONGEST_SESSION",
    "MIN_NOTICE_MINUTES",
    "SESSION_DURATION_MINUTES",
    "BlockedWindow",
    "BookingWindow",
    "DatedException",
    "NextAvailableState",
    "UnknownTimezoneError",
    "UtcInterval",
    "WeeklyWindow",
    "bookable",
    "booking_window",
    "in_zone",
    "local_date",
    "local_day_start",
    "normalise_timezone",
    "project",
    "unavailable_windows",
    "utc_midnight",
]


#: How far ahead a caller who does not say wants to look. A week is the booking
#: horizon most people actually use, and it keeps the default answer small; a
#: client planning further out asks for further out.
DEFAULT_PROJECTION_DAYS = 7


#: The most two IANA zones' local dates can differ by: UTC-12 and UTC+14 are 26
#: hours apart, which spans two date boundaries.
ZONE_DATE_GAP = 2


@dataclass(frozen=True, slots=True)
class BookingWindow:
    """How far ahead offerings may be booked, as this deployment configures it.

    ``max_days`` is what any offering or mentor may set, and the widest span one
    `/slots` range may cover — every day in a range is resolved on demand by a
    public endpoint, so the bound is also the guard against a request asking for
    a decade (measured at 56: 1,792 slots, 4ms). ``default_days`` is what an
    offering gets when neither it nor its mentor sets one. A stored window above
    ``max_days`` is clamped on read (`booking_rules.effective_window_days`).
    """

    max_days: int
    default_days: int

    @property
    def projection_days(self) -> int:
        """Calendar days to project to see every slot the window can offer.

        The cutoff is the instant `now + max_days`, which usually falls mid-day,
        so the window touches `max_days + 1` calendar dates. Projecting one day
        fewer misses bookable slots on the last, partial day; the instant cutoff
        then drops whatever on that day starts too late. One rule for the
        refresh and the implicit `/slots` range.
        """
        return self.max_days + 1

    @property
    def range_cap_days(self) -> int:
        """The widest `/slots` range a client may ask for: every date the window
        touches (`projection_days`) plus `ZONE_DATE_GAP` days of padding on each
        side.

        A client asks in the *viewer's* calendar dates and `/slots` reads them in
        the mentor's zone. Two zones' dates can differ by up to `ZONE_DATE_GAP`
        either way, so a request padded by that much before the viewer's today
        and after the window's last date covers the mentor's whole window from
        any zone (`test_slots_range_cap` checks both edges for the worst pair at
        every hour). Wider than `projection_days` and still safe: the instant
        cutoff, not the range, decides what is bookable.
        """
        return self.projection_days + 2 * ZONE_DATE_GAP


def booking_window(settings: Settings) -> BookingWindow:
    """The configured window, from settings the caller already holds.

    Required rather than fetched, for the reason `credit_ladder` gives: an app
    built with explicit settings must run on them, not on the process's.
    """
    return BookingWindow(
        max_days=settings.max_booking_window_days,
        default_days=settings.default_booking_window_days,
    )


#: The break after each session, in minutes (#204): what may be set. The design
#: offers 0/10/15/30; two hours leaves room without letting a typo hide a day.
BREAK_AFTER_MINUTES = (0, 120)

#: No break unless a mentor or an offering asks for one.
DEFAULT_BREAK_MINUTES = 0

#: How long a session may run, in minutes: what an offering or a mentor's
#: default may set. The same bounds as the `duration_minutes_valid` CHECK on
#: both tables that carry a duration, and pinned to it by a test (#8).
SESSION_DURATION_MINUTES = (5, 480)

#: The longest a session may run, as a span: the upper duration bound.
LONGEST_SESSION = dt.timedelta(minutes=SESSION_DURATION_MINUTES[1])

#: How long a session runs when neither the offering nor its mentor says (#216).
DEFAULT_DURATION_MINUTES = 60

#: How far ahead a booking must be made, in minutes: what an offering or a
#: mentor's default may set (#104). **24 hours is the platform floor** — no
#: same-day booking — and 72 the current ceiling. A 6-hour option was asked for
#: on 2026-09-29 and declined: a request's answer deadline is the response
#: window before the start (decision 278, at least an hour), so at 6 hours'
#: notice a request could expire the moment it was made.
#: The columns' `CHECK`s are sanity only; this is the product rule.
MIN_NOTICE_MINUTES = (NOTICE_FLOOR_MINUTES, NOTICE_CEILING_MINUTES)

#: The notice when neither the offering nor its mentor says: the floor (#104).
DEFAULT_MIN_NOTICE_MINUTES = MIN_NOTICE_MINUTES[0]


#: Why a mentor's calendar grant is dead, in the platform's own words.
#:
#: **Ours, never the provider's.** A Google body never reaches a mentor: the one
#: failure that carries one is transient, and is logged rather than stored.
#:
#: Here rather than beside either writer because there are two of them — the
#: token refresh that Google refuses, and the sweep that cannot open a stored
#: credential after a key rotation — and three readers that describe the set: the
#: schema's docstring, the `Field` description that reaches the OpenAPI document,
#: and the ORM column comment. Five copies of the same two sentences is the
#: defect non-negotiable #8 names, and the copies are what let the published
#: description keep advertising the old pair after a writer changed.
#:
#: Adding one means a client meets a value its copy does not cover, so
#: `CALENDAR_FAILURE_REASONS` is pinned to the published description by a test.
CALENDAR_REVOKED = "the grant was revoked or has expired"
CALENDAR_CREDENTIAL_UNREADABLE = "the stored credential could not be opened"
CALENDAR_FAILURE_REASONS = (CALENDAR_REVOKED, CALENDAR_CREDENTIAL_UNREADABLE)


class NextAvailableState(StrEnum):
    """What a stored next free time means (ADR 0029), for a mentor and for each
    session type (decision 284). Computed in SQL (`infra.db.next_available_state`),
    never stored."""

    #: The stored time is vouched for: it is still free to book.
    OPEN = "open"
    #: Nothing is free inside the booking window, or strangers cannot book.
    NONE = "none"
    #: Not known yet: the refresh job has not looked since something changed.
    REFRESHING = "refreshing"


class UnknownTimezoneError(ValueError):
    """A timezone that is not in the tz database.

    A ``ValueError`` subclass on purpose: Pydantic turns one into a 422 without
    the API layer knowing anything about this module, and the ETL's
    ``_resolve_timezone`` wraps it with the Bubble id it has and the API does
    not.
    """


def normalise_timezone(name: str) -> str:
    """A trimmed IANA name, or a refusal.

    **The single check in the project.** ``availability_rules.timezone`` and
    ``availability_exceptions.timezone`` are `text` with no CHECK, because
    `pg_timezone_names` is not immutable and PostgreSQL will not accept it in
    one — so there is nothing behind this. An unrecognised value passes NOT NULL
    and then raises inside ``project`` when somebody's availability is rendered,
    which is a long way from whoever typed it.

    Trimmed as well as validated: ``" America/New_York "`` is a name `ZoneInfo`
    rejects, and storing it unstripped would defer the same failure.

    **A name is looked up in the zone database's own list, never on disk.**
    `ZoneInfo` opens a file named by its input, so a crafted name (300
    characters, ``a*b``) raised an `OSError` this missed, a 500; and a
    case-insensitive filesystem accepted ``utc`` that Linux refuses (security
    and code review, 2026-11-11). Membership answers the same everywhere.
    """
    trimmed = name.strip()
    if trimmed not in _iana_names():
        raise UnknownTimezoneError(f"{name[:64]!r} is not an IANA timezone")
    return trimmed


@functools.cache
def _iana_names() -> frozenset[str]:
    """Every zone name the installed database holds, read once per process."""
    return frozenset(available_timezones())


@dataclass(frozen=True, slots=True, order=True)
class UtcInterval:
    """A half-open span of real time, ``[start, end)``.

    Half-open so that a window ending at 12:00 and one starting at 12:00 are
    adjacent rather than overlapping — the same reason the ``timerange`` in the
    exclusion constraint and the ``daterange`` on exceptions are both ``[)``.
    """

    start: dt.datetime
    end: dt.datetime


@dataclass(frozen=True, slots=True)
class WeeklyWindow:
    """One recurring weekly window, as declared.

    Deliberately **not** the ORM row: ``domain`` imports no other layer, and the
    projection has no opinion on ``is_active`` or ``deleted_at``. Those are
    columns, filtered by the query that fetches the rows — the partial index on
    ``availability_rules`` exists for exactly that. Repeating the filter here
    would put one rule in two places.
    """

    #: 0 = Sunday, matching the legacy ``dayOfWeekIn``.
    day_of_week: int
    #: ``end_time`` must be strictly later than ``start_time`` on the clock: a
    #: window crossing midnight is stored as two rows on two weekdays, and the
    #: database refuses the alternative (``CHECK (end_time > start_time)``).
    #: This type is also constructed from ``scripts/``, which no gate checks, so
    #: the precondition is stated rather than assumed — a reversed window
    #: resolves to a negative span and is dropped silently.
    start_time: dt.time
    end_time: dt.time
    #: IANA name. Per row, because the legacy column was.
    timezone: str


@dataclass(frozen=True, slots=True)
class DatedException:
    """A date range on which the weekly rules do not apply as written.

    ``start_date`` is inclusive and ``end_date`` exclusive, matching the
    ``daterange [)`` the rows are stored in. Null times mean the whole day —
    which is every migrated row, since legacy ``CalendarExtra`` carries only
    dates.
    """

    kind: AvailabilityExceptionType
    start_date: dt.date
    end_date: dt.date
    timezone: str
    start_time: dt.time | None = None
    end_time: dt.time | None = None


def project(
    *,
    rules: Sequence[WeeklyWindow],
    exceptions: Sequence[DatedException],
    start: dt.date,
    end: dt.date,
) -> tuple[UtcInterval, ...]:
    """Declared availability over ``[start, end)``, as UTC intervals.

    Overrides are added to whatever the rules describe; blocks are then removed
    from the union. **Blocks are applied last and therefore win**, which is the
    settled precedence: a mentor marking themselves away is never silently
    overridden by an older one-off, and the cost of being wrong that way is a
    mentor with no booking rather than a mentor booked on their holiday.

    The returned intervals are sorted, non-overlapping and non-empty. Nothing
    downstream has to normalise again, and subtracting sessions or free/busy
    from an arbitrary set is materially harder than from this one.
    """
    available = [
        *_from_rules(rules, start, end),
        *_from_exceptions(exceptions, AvailabilityExceptionType.OVERRIDE, start, end),
    ]
    blocked = _from_exceptions(exceptions, AvailabilityExceptionType.BLOCK, start, end)
    return tuple(_subtract(_merge(available), _merge(blocked)))


def bookable(
    *,
    rules: Sequence[WeeklyWindow],
    exceptions: Sequence[DatedException],
    busy: Sequence[UtcInterval],
    duration_minutes: int,
    min_notice_minutes: int,
    now: dt.datetime,
    start: dt.date,
    end: dt.date,
) -> tuple[UtcInterval, ...]:
    """Slots someone could actually book, over ``[start, end)``.

    Declared availability minus what is already taken, minus anything too soon
    to book, sliced into spans of ``duration_minutes``.

    **``busy`` is intervals, not sessions.** This module knows nothing about a
    session row, and the next thing to subtract is Google free/busy, which
    arrives as intervals and nothing else. One parameter serves both, and the
    caller is the only place that knows a session's window is
    ``starts_at`` plus its *stored* duration rather than its session type's
    current one.

    **The mentor's window defines the grid, and a booking never moves it.**
    Slots start at the window's start and step by the duration, so a 09:00-12:00
    window at 45 minutes offers 09:00, 09:45, 10:30 and 11:15 — and never 09:15.
    A session ending at 09:20 does **not** open a slot at 09:20: it removes the
    slots it overlaps and leaves the rest where they were. Re-anchoring to each
    free run instead would mean booking one session silently changes the start
    times offered for every other, which is confusing to a mentor reading their
    own day and unstable for a client rendering it. A slot must also fit
    *whole*: the tail of a window too short for one more session yields nothing
    rather than a slot running past the time the mentor declared.

    **A block is not a booking, and it does re-grid.** Exceptions are handled by
    `project`, which returns *declared availability* — a mentor blocking
    10:00-10:30 has redefined their day, and the window that comes back is the
    one they now declare. Consuming a slot and redefining the window are
    different acts, and only the second changes what the grid is anchored to.

    **Notice moves the floor, not the grid.** A slot is dropped when it starts
    before ``now + min_notice_minutes``; it is not re-aligned to that moment.
    Aligning to the cutoff would make the offered times drift minute by minute
    as the clock moves, so two clients asking seconds apart would see different
    slots for the same free window.

    That cutoff is also what keeps the past out. With zero notice it is ``now``,
    so a window that has already begun offers only the slots still ahead of it —
    which is why a *missed* session needs no special handling anywhere: its time
    has passed, and passed time is never offered.

    Stepping happens in UTC, on the instants ``project`` returned. A step in
    local time would gain or lose an hour twice a year, silently and only for
    the mentors whose zone observes it.
    """
    # A non-positive duration would step forever. It is `NOT NULL` in the
    # database and this is still checked, because `scripts/` constructs domain
    # types directly and no gate sees it — the same reason `WeeklyWindow`
    # states its precondition rather than assuming it.
    if duration_minutes <= 0:
        return ()

    taken = _merge(busy)
    step = dt.timedelta(minutes=duration_minutes)
    cutoff = now + dt.timedelta(minutes=min_notice_minutes)

    slots: list[UtcInterval] = []
    for window in project(rules=rules, exceptions=exceptions, start=start, end=end):
        cursor = window.start
        while cursor + step <= window.end:
            slot = UtcInterval(cursor, cursor + step)
            if cursor >= cutoff and not _overlaps(slot, taken):
                slots.append(slot)
            cursor += step
    return tuple(slots)


def _overlaps(slot: UtcInterval, taken: Sequence[UtcInterval]) -> bool:
    """Whether anything already booked runs across this slot.

    Half-open on both sides, so a session ending at 09:45 and a slot starting at
    09:45 do not overlap — the same `[)` the exclusion constraint, the weekly
    windows and the exception `daterange` all use. Getting this boundary wrong
    either loses a bookable slot or offers one that is taken, and the two look
    equally plausible from outside.
    """
    return any(booked.start < slot.end and slot.start < booked.end for booked in taken)


# --------------------------------------------------------------------------
# Resolution — wall clock to instant
# --------------------------------------------------------------------------


def _dates(start: dt.date, end: dt.date) -> Iterator[dt.date]:
    for offset in range(max((end - start).days, 0)):
        yield start + dt.timedelta(days=offset)


def _resolve(day: dt.date, moment: dt.time, zone: ZoneInfo) -> dt.datetime:
    """One wall-clock time on one date, as an instant.

    ``fold=0`` is RFC 5545's rule for both a repeated and a nonexistent local
    time, and it is normalised here rather than inherited. ``datetime.combine``
    takes ``fold`` from the ``time`` it is given, so a caller constructing
    ``time(1, 30, fold=1)`` would silently get the *second* occurrence of an
    ambiguous hour — the spec violated by an argument nobody looked at. Setting
    it enforces the rule instead of assuming it.
    """
    return dt.datetime.combine(day, moment.replace(fold=0), tzinfo=zone).astimezone(dt.UTC)


def local_day_start(day: dt.date, timezone: str) -> dt.datetime:
    """The instant a calendar date begins in a zone — its local midnight, in UTC.

    The one way a client's calendar date becomes an instant (`_resolve`'s fold
    rule included), so a date range a person picks means their own midnights.
    """
    return _resolve(day, dt.time(0), ZoneInfo(timezone))


def utc_midnight(day: dt.date) -> dt.datetime:
    """The instant ``day`` begins in UTC."""
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


def in_zone(timezone: str, moment: dt.datetime) -> dt.datetime:
    """``moment``, the same instant, on the wall clock of a zone."""
    return moment.astimezone(ZoneInfo(timezone))


def local_date(timezone: str, moment: dt.datetime) -> dt.date:
    """The calendar date ``moment`` falls on in a zone: `local_day_start`'s inverse."""
    return in_zone(timezone, moment).date()


@dataclass(frozen=True, slots=True)
class BlockedWindow:
    """One row's worth of a block: a local date and the hours it covers."""

    date: dt.date
    start_time: dt.time
    end_time: dt.time


def unavailable_windows(
    *, starts_at: dt.datetime, duration_minutes: int, timezone: str
) -> tuple[BlockedWindow, ...]:
    """A session's hours, expressed as the exception rows that would block them.

    **A mentor cancelling and saying they are not free records an ordinary
    availability exception**, so this converts the one thing the session knows —
    a UTC instant and a length — into the shape that table stores.

    **More than one row when the session crosses local midnight**, and it is
    reachable rather than theoretical. A *declared* window can never cross
    midnight, because `availability_window_ordered` requires `end_time >
    start_time` and a slot must fit whole inside one — but that constraint is in
    the **rule's** timezone, and nothing requires a rule's zone to be the
    mentor's own. A mentor in Lagos with a window declared in New York time can
    therefore hold a session that spans midnight where they live. Unsplit, the
    row would violate that same CHECK and the cancellation would fail with a
    `500` on a session the mentor is entitled to call off.

    **A segment ending exactly at local midnight ends at `time.max` instead**,
    because a window is `[start_time, end_time)` on one date and there is no
    `24:00` to write. It leaves the final microsecond of the day unblocked,
    which no slot can occupy — the shortest offering is minutes long. The
    alternative is blocking the whole of the following day, which is a real
    cost to a mentor rather than a theoretical one.

    Times are resolved through the same DST rule as every other window here:
    the end is computed in UTC and converted, never by adding a `timedelta` to a
    local wall clock, which drifts by an hour across a transition.
    """
    zone = ZoneInfo(timezone)
    local_start = starts_at.astimezone(zone)
    local_end = session_ends_at(starts_at, duration_minutes).astimezone(zone)

    windows: list[BlockedWindow] = []
    day = local_start.date()
    while day <= local_end.date():
        opens = max(local_start, _resolve(day, dt.time.min, zone).astimezone(zone))
        midnight = _resolve(day + dt.timedelta(days=1), dt.time.min, zone).astimezone(zone)
        closes = min(local_end, midnight)
        if closes > opens:
            windows.append(
                BlockedWindow(
                    date=day,
                    start_time=opens.timetz().replace(tzinfo=None),
                    end_time=(
                        dt.time.max if closes == midnight else closes.timetz().replace(tzinfo=None)
                    ),
                )
            )
        day += dt.timedelta(days=1)
    return tuple(windows)


def _span(
    day: dt.date, start_time: dt.time | None, end_time: dt.time | None, timezone: str
) -> UtcInterval:
    """A window on one date, or the whole of that date when times are absent.

    "Whole day" is midnight to midnight **in the exception's own zone**, so it
    is 24 hours of local time rather than of UTC — those differ across a
    transition, and using UTC would leave an hour of a blocked day bookable.
    """
    zone = ZoneInfo(timezone)
    if start_time is None or end_time is None:
        return UtcInterval(
            _resolve(day, dt.time.min, zone),
            _resolve(day + dt.timedelta(days=1), dt.time.min, zone),
        )
    return UtcInterval(_resolve(day, start_time, zone), _resolve(day, end_time, zone))


def legacy_weekday(day: dt.date) -> int:
    """0 = Sunday, the legacy ``dayOfWeekIn`` convention every rule stores.
    `isoweekday()` is Monday=1..Sunday=7, so `% 7` lands Sunday on 0."""
    return day.isoweekday() % 7


def _from_rules(
    rules: Sequence[WeeklyWindow], start: dt.date, end: dt.date
) -> Iterator[UtcInterval]:
    for day in _dates(start, end):
        weekday = legacy_weekday(day)
        for rule in rules:
            if rule.day_of_week != weekday:
                continue
            # A window resolving to zero length fell inside a spring-forward
            # gap — not a very short window, a window that does not exist.
            # It is dropped in `_subtract`, which is the single place empty
            # spans die; a guard here as well would be a second copy of one
            # rule that no test could tell apart from the first.
            yield _span(day, rule.start_time, rule.end_time, rule.timezone)


def _from_exceptions(
    exceptions: Sequence[DatedException],
    kind: AvailabilityExceptionType,
    start: dt.date,
    end: dt.date,
) -> Iterator[UtcInterval]:
    for exception in exceptions:
        if exception.kind is not kind:
            continue
        # Widened by a day at each end, deliberately. The clamp used to be the
        # calendar intersection with the projection range, which is wrong the
        # moment the exception's zone differs from the rule's: a whole-day New
        # York block covers 05:00Z to 05:00Z the next day, so it genuinely
        # overlaps a Kolkata window sitting on the *following* calendar date.
        # Clipping by date dropped it, and the answer then depended on the
        # caller's query window rather than on the data.
        #
        # A day either side is enough because no zone is more than 26 hours from
        # any other. UTC subtraction decides the rest, which is the only
        # arithmetic that can.
        for day in _dates(
            max(exception.start_date, start - dt.timedelta(days=1)),
            min(exception.end_date, end + dt.timedelta(days=1)),
        ):
            yield _span(day, exception.start_time, exception.end_time, exception.timezone)


# --------------------------------------------------------------------------
# Interval arithmetic, entirely in UTC
# --------------------------------------------------------------------------


def _merge(intervals: Iterable[UtcInterval]) -> list[UtcInterval]:
    """Sorted, with overlapping and touching spans folded together.

    **Empty spans are dropped here, and this is the only place they are.** A
    window declared inside a spring-forward gap resolves to zero length, and it
    matters on both sides: as availability it is a bookable window of no
    duration, and as a *block* it is worse — `_subtract` would treat it as a
    real boundary and cut one window into two adjacent halves, breaking the
    promise that nothing downstream has to normalise again.
    """
    merged: list[UtcInterval] = []
    for interval in sorted(intervals):
        if interval.end <= interval.start:
            continue
        if merged and interval.start <= merged[-1].end:
            merged[-1] = UtcInterval(merged[-1].start, max(merged[-1].end, interval.end))
        else:
            merged.append(interval)
    return merged


def _subtract(available: list[UtcInterval], blocked: list[UtcInterval]) -> Iterator[UtcInterval]:
    """Every part of ``available`` not covered by ``blocked``.

    One available span can produce two results — a block through the middle of a
    morning leaves a window either side of it — which is why this yields rather
    than returning one interval per input.

    **This is also where empty spans die, and it is the only place.** Both
    ``yield`` sites are guarded by a strict ``<``, so a window that resolved to
    zero length — one declared inside a spring-forward gap — cannot leave here.
    An earlier version also filtered at resolution; a mutation batch showed that
    guard was unreachable, because this function had already made it impossible
    for such an interval to escape.
    """
    for interval in available:
        cursor = interval.start
        for block in blocked:
            if block.end <= cursor or block.start >= interval.end:
                continue
            if block.start > cursor:
                yield UtcInterval(cursor, block.start)
            cursor = max(cursor, block.end)
            if cursor >= interval.end:
                break
        if cursor < interval.end:
            yield UtcInterval(cursor, interval.end)
