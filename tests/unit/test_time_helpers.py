"""Each time rule the DRY audit found repeated has one definition, and every
copy behaves as it does (CLAUDE.md non-negotiable 8)."""

from __future__ import annotations

import datetime as dt
from itertools import pairwise
from uuid import uuid4

import pytest
from scripts.wrap_edition import _utc_day
from sqlalchemy.dialects import postgresql

from app.core.errors import BookingOverlapError
from app.domain import availability, instants, mentor_stats
from app.domain.analytics import Period, series_buckets
from app.domain.analytics_minutes import to_date
from app.domain.attendance import JOIN_LEAD_CEILING, PRESENCE_RECORDS_PATIENCE
from app.domain.booking_limits import LiveBooking, limit_breached
from app.domain.credits import end_of_month
from app.domain.session_minutes import LONGEST_STAY
from app.domain.thank_you_videos import end_of_day
from app.domain.transform import availability as transform_availability
from app.domain.transform import sessions as transform_sessions
from app.infra.db import predicates

START = dt.datetime(2026, 12, 22, 9, tzinfo=dt.UTC)

# -- session duration bounds ----------------------------------------------------


def test_the_transform_refuses_exactly_what_the_duration_bounds_refuse() -> None:
    assert availability.SESSION_DURATION_MINUTES == (5, 480)
    assert transform_sessions._duration("5") == 5
    assert transform_sessions._duration("480") == 480
    assert transform_sessions._duration("4") is None
    assert transform_sessions._duration("481") is None


# -- the longest session -------------------------------------------------------


def test_the_longest_session_is_the_upper_duration_bound() -> None:
    longest = availability.LONGEST_SESSION
    assert longest == dt.timedelta(minutes=availability.SESSION_DURATION_MINUTES[1])
    assert longest == dt.timedelta(hours=8)


def test_the_longest_stay_spans_the_longest_session() -> None:
    expected = JOIN_LEAD_CEILING + dt.timedelta(hours=8) + PRESENCE_RECORDS_PATIENCE
    assert expected == LONGEST_STAY


# -- session end ------------------------------------------------------------------


def _held(starts_at: dt.datetime, minutes: int) -> list[LiveBooking]:
    return [LiveBooking(mentor_id=uuid4(), starts_at=starts_at, duration_minutes=minutes)]


def test_a_booking_that_starts_as_another_ends_does_not_overlap() -> None:
    later = START + dt.timedelta(minutes=60)
    assert (
        limit_breached(_held(START, 60), mentor_id=uuid4(), starts_at=later, duration_minutes=30)
        is None
    )


def test_a_booking_that_starts_before_another_ends_overlaps() -> None:
    later = START + dt.timedelta(minutes=59)
    refusal = limit_breached(
        _held(START, 60), mentor_id=uuid4(), starts_at=later, duration_minutes=30
    )
    assert isinstance(refusal, BookingOverlapError)


def test_a_legacy_window_ends_one_session_after_its_start() -> None:
    assert transform_availability._one_session(dt.time(9), 60) == dt.time(10)
    assert transform_availability._one_session(dt.time(23, 30), 60) is None
    assert transform_availability._one_session(dt.time(9), None) is None


# -- UTC midnight -----------------------------------------------------------------


def test_utc_midnight_is_the_start_of_the_utc_day() -> None:
    day = dt.date(2026, 3, 29)
    assert availability.utc_midnight(day) == dt.datetime(2026, 3, 29, tzinfo=dt.UTC)
    assert availability.utc_midnight(day).tzinfo is dt.UTC
    assert availability.utc_midnight(day) == availability.local_day_start(day, "UTC")


def test_an_invite_ends_at_the_next_utc_midnight() -> None:
    assert end_of_day(dt.date(2026, 12, 31)) == dt.datetime(2027, 1, 1, tzinfo=dt.UTC)


def test_a_wrap_date_argument_is_that_utc_midnight() -> None:
    assert _utc_day("2026-12-01") == dt.datetime(2026, 12, 1, tzinfo=dt.UTC)


# -- zone conversion --------------------------------------------------------------


def test_in_zone_is_the_same_instant_on_the_zones_clock() -> None:
    moment = dt.datetime(2026, 12, 22, 23, 30, tzinfo=dt.UTC)
    local = availability.in_zone("Africa/Lagos", moment)
    assert local == moment
    assert (local.date(), local.hour, local.minute) == (dt.date(2026, 12, 23), 0, 30)
    assert availability.local_date("Africa/Lagos", moment) == dt.date(2026, 12, 23)


# -- the aware-datetime guard -----------------------------------------------------


def test_require_aware_refuses_a_naive_datetime_with_the_callers_words() -> None:
    with pytest.raises(ValueError, match=r"^now must be timezone-aware$"):
        instants.require_aware(dt.datetime(2026, 1, 1), "now must be timezone-aware")


def test_require_aware_passes_an_aware_datetime() -> None:
    instants.require_aware(dt.datetime(2026, 1, 1, tzinfo=dt.UTC), "unused")


def test_the_guarded_callers_keep_their_own_refusals() -> None:
    naive = dt.datetime(2026, 1, 1)
    with pytest.raises(ValueError, match=r"^now must be timezone-aware$"):
        mentor_stats.window_ending(naive, 7)
    with pytest.raises(ValueError, match=r"^end_of_month needs an aware datetime"):
        end_of_month(naive)
    assert mentor_stats.window_ending(START, 7).until == START


# -- user-local time in SQL -------------------------------------------------------


def test_user_local_is_the_users_wall_clock_in_sql() -> None:
    at = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)
    sql = str(predicates.user_local(at).compile(dialect=postgresql.dialect()))
    assert sql == "timezone(users.timezone, %(timezone_1)s)"


# -- day spans --------------------------------------------------------------------


def test_the_to_date_spans_are_day_spans() -> None:
    quarter, year = to_date(dt.date(2027, 5, 9))
    assert quarter == mentor_stats.DaySpan(dt.date(2027, 4, 1), dt.date(2027, 5, 10))
    assert year == mentor_stats.DaySpan(dt.date(2027, 1, 1), dt.date(2027, 5, 10))
    assert isinstance(quarter, mentor_stats.DaySpan)


def test_the_north_star_buckets_are_adjacent_local_days() -> None:
    buckets = series_buckets(
        Period(first=dt.date(2026, 11, 1), last=dt.date(2026, 11, 3), tz="Africa/Lagos")
    )
    lagos = [dt.datetime(2026, 10, 31, 23, tzinfo=dt.UTC) + dt.timedelta(days=d) for d in range(4)]
    assert buckets == [mentor_stats.Window(since=a, until=b) for a, b in pairwise(lagos)]
