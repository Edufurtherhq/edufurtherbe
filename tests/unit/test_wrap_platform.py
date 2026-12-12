"""The Platform wrap's figures, added up from every letter mentor's sessions
(decision 379, PRD 32)."""

import datetime as dt
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.domain.wrap_figures import Held, Rating
from app.domain.wrap_platform import (
    DESTINATIONS_SHOWN,
    ORIGINS_SHOWN,
    PLATFORM_TOPICS_SHOWN,
    CountryCount,
    YearCount,
    average_minutes,
    platform_figures,
    platform_tally,
)

LAGOS = ZoneInfo("Africa/Lagos")
TORONTO = ZoneInfo("America/Toronto")
A, B, C = uuid4(), uuid4(), uuid4()
NAMES = {f"t{i}": f"Topic {i}" for i in range(8)}
ORDER = list(NAMES)


def held(mentee: UUID, at: str, minutes: int = 60, topics: tuple[str, ...] = ()) -> Held:
    return Held(mentee, dt.datetime.fromisoformat(at), minutes, topics)


def figures(per_mentor, **over):  # type: ignore[no-untyped-def]
    given = {
        "sessions_booked": 10,
        "by_year": [YearCount(2025, 1, 30), YearCount(2026, 2, 10)],
        "names": NAMES,
        "order": ORDER,
        "origins": [],
        "destinations": [],
        "reviews": None,
    }
    given.update(over)
    return platform_figures(platform_tally(per_mentor), **given)


def test_the_platform_adds_up_every_mentor_in_their_own_time_zone() -> None:
    # 23:30 UTC on Sunday 31 May is Monday 1 June in Lagos, still Sunday in Toronto.
    lagos = [held(A, "2026-05-31T23:30:00+00:00", 45), held(B, "2026-03-02T10:00:00+00:00", 60)]
    toronto = [held(A, "2026-05-31T23:30:00+00:00", 30)]

    f = figures([(lagos, LAGOS), (toronto, TORONTO)])

    assert (f.mentors, f.mentees, f.pairs, f.sessions, f.minutes) == (2, 2, 3, 3, 135)
    assert f.months[5] == 1 and f.months[4] == 1 and f.months[2] == 1
    assert f.weekdays[0] == 2 and f.weekdays[6] == 1
    assert f.favourite_day == 1 and f.favourite_day_pct == 67
    assert f.avg_session_minutes == 45


def test_share_of_all_time_is_this_windows_requests_over_every_request() -> None:
    f = figures([([held(A, "2026-03-02T10:00:00+00:00")], LAGOS)])

    # 10 of 40 requests ever made.
    assert f.sessions_booked == 10
    assert f.share_of_all_time_pct == 25


def test_an_empty_year_reads_zeros_and_nulls() -> None:
    f = figures([], sessions_booked=0, by_year=[])

    assert (f.mentors, f.mentees, f.pairs, f.sessions, f.minutes) == (0, 0, 0, 0, 0)
    assert f.avg_session_minutes == 0 and f.share_of_all_time_pct == 0
    assert f.busiest_month is None and f.favourite_day is None
    assert f.months == [0] * 12 and f.weekdays == [0] * 7
    assert f.topics == [] and f.rating is None


def test_topics_origins_and_destinations_are_capped_most_first() -> None:
    rows = [
        held(A, "2026-03-02T10:00:00+00:00", topics=(f"t{i}",))
        for i in range(8)
        for _ in range(i + 1)
    ]
    countries = [CountryCount(f"C{i}", f"Country {i}", 10 - i) for i in range(10)]

    f = figures([(rows, LAGOS)], origins=countries, destinations=countries, reviews=Rating(4.5, 3))

    assert [t.slug for t in f.topics] == ["t7", "t6", "t5", "t4", "t3", "t2"]
    assert len(f.topics) == PLATFORM_TOPICS_SHOWN == 6
    assert [c.code for c in f.origins] == [f"C{i}" for i in range(ORIGINS_SHOWN)]
    assert ORIGINS_SHOWN == 7 and DESTINATIONS_SHOWN == 5
    assert len(f.destinations) == 5
    assert f.rating == Rating(4.5, 3)


def test_the_average_session_rounds_half_up() -> None:
    assert average_minutes(90, 2) == 45
    assert average_minutes(91, 2) == 46
    assert average_minutes(0, 0) == 0
