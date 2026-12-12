"""Every letter mentor's wrap figures, read from the database (decision 379)."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import add_session, add_session_type, make_public_mentor

from app.domain.mentor_stats import Window
from app.infra.db.demo_seed import DEMO_DOMAIN
from app.infra.db.wrap_figures import (
    MentorWrap,
    audience_figures,
    mentor_figures,
    quote_candidates,
)
from conftest import add_user

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

#: A year no other fixture writes sessions into.
WINDOW = Window(dt.datetime(2022, 1, 1, tzinfo=dt.UTC), dt.datetime(2023, 1, 1, tzinfo=dt.UTC))
NOW = dt.datetime(2022, 12, 18, tzinfo=dt.UTC)


def at(day: str, hour: int = 10) -> dt.datetime:
    return dt.datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00")


async def a_mentor(
    engine: AsyncEngine, *, timezone: str = "Africa/Lagos", domain: str = "example.test"
) -> UUID:
    async with engine.begin() as conn:
        mentor = await add_user(
            conn,
            f"wrap-mentor-{uuid4()}@{domain}",
            first_name="Goodness",
            primary_role="mentor",
            timezone=timezone,
            created_at=dt.datetime(2021, 3, 1, tzinfo=dt.UTC),
        )
    return mentor


async def a_mentee(engine: AsyncEngine, *, domain: str = "example.test") -> UUID:
    async with engine.begin() as conn:
        return await add_user(conn, f"wrap-mentee-{uuid4()}@{domain}", first_name="Ada")


async def sql(engine: AsyncEngine, statement: str, **params: object) -> None:
    async with engine.begin() as conn:
        await conn.execute(text(statement), params)


async def figures(engine: AsyncEngine) -> dict[UUID, MentorWrap]:
    async with AsyncSession(engine) as session:
        return {w.mentor_id: w for w in await audience_figures(session, WINDOW, now=NOW)}


async def test_the_audience_is_mentors_who_held_a_session_in_the_window(
    db_engine: AsyncEngine,
) -> None:
    held, outside, cancelled, deleted = [await a_mentor(db_engine) for _ in range(4)]
    await add_session(db_engine, held, starts_at=at("2022-05-04"))
    await add_session(db_engine, outside, starts_at=at("2023-01-01", 0))
    await add_session(db_engine, cancelled, starts_at=at("2022-05-04"), status="cancelled")
    await add_session(db_engine, deleted, starts_at=at("2022-05-04"))
    await sql(db_engine, "UPDATE users SET deleted_at = now() WHERE id = :u", u=deleted)

    assert set(await figures(db_engine)) == {held}


async def test_internal_accounts_are_neither_in_the_audience_nor_in_a_share(
    db_engine: AsyncEngine,
) -> None:
    # A demo-domain address is what makes an account internal.
    real, internal = await a_mentor(db_engine), await a_mentor(db_engine, domain=DEMO_DOMAIN)
    demo_mentee = await a_mentee(db_engine, domain=DEMO_DOMAIN)
    await add_session(db_engine, real, minutes=60, starts_at=at("2022-05-04"))
    await add_session(db_engine, real, mentee=demo_mentee, minutes=60, starts_at=at("2022-05-05"))
    await add_session(db_engine, internal, minutes=120, starts_at=at("2022-05-04"))
    by_id = await figures(db_engine)

    assert set(by_id) == {real}
    assert by_id[real].figures.sessions == 1
    assert by_id[real].figures.share_pct == 100.0


async def test_a_mentor_s_counts_minutes_and_calendar(db_engine: AsyncEngine) -> None:
    mentor = await a_mentor(db_engine)
    ada, bo = await a_mentee(db_engine), await a_mentee(db_engine)
    first = await add_session(db_engine, mentor, mentee=ada, minutes=45, starts_at=at("2022-03-02"))
    await add_session(db_engine, mentor, mentee=ada, minutes=30, starts_at=at("2022-03-09"))
    # 23:30 UTC on Tue 31 May is Wed 1 June in Lagos.
    await add_session(db_engine, mentor, mentee=bo, minutes=60, starts_at=at("2022-05-31", 23))
    await sql(
        db_engine,
        "UPDATE sessions SET starts_at = starts_at + interval '30 minutes', measured_minutes = 0 "
        "WHERE mentee_id = :b",
        b=bo,
    )
    # Measured longer than booked: the longer counts.
    await sql(db_engine, "UPDATE sessions SET measured_minutes = 50 WHERE id = :s", s=first)
    # Held before the window: all time only.
    await add_session(db_engine, mentor, minutes=60, starts_at=at("2021-06-01"))

    f = (await figures(db_engine))[mentor].figures

    assert (f.sessions, f.minutes, f.mentees, f.returning) == (3, 140, 2, 1)
    assert f.months[2] == 2 and f.months[5] == 1 and f.months[4] == 0
    assert f.busiest_month == 3 and f.active_months == 2
    assert f.weekdays == [0, 0, 3, 0, 0, 0, 0]
    assert (f.favourite_day, f.favourite_day_pct) == (3, 100)
    assert (f.all_time.sessions, f.all_time.mentees) == (4, 3)
    assert f.all_time.months == 21


async def test_topics_come_from_the_session_type_else_the_legacy_topic(
    db_engine: AsyncEngine,
) -> None:
    mentor = await make_public_mentor(db_engine, f"wrap-topics-{uuid4()}")
    await add_session_type(db_engine, mentor, service_offering="test-preparation")
    typed = await add_session(db_engine, mentor, starts_at=at("2022-02-01"))
    legacy = [await add_session(db_engine, mentor, starts_at=at("2022-02-02")) for _ in range(3)]
    await sql(
        db_engine,
        "UPDATE sessions SET session_type_id = NULL, topic = :t WHERE id = ANY(:ids)",
        t=" Statement of Purpose ",
        ids=legacy[:2],
    )
    await sql(
        db_engine,
        "UPDATE sessions SET session_type_id = NULL, topic = 'something new' WHERE id = :s",
        s=legacy[2],
    )
    # A typed session's own offerings win over any legacy text it carries.
    await sql(
        db_engine, "UPDATE sessions SET topic = 'Statement of Purpose' WHERE id = :s", s=typed
    )

    topics = (await figures(db_engine))[mentor].figures.topics

    assert [(t.slug, t.pct) for t in topics] == [
        ("document-preparation", 67),
        ("test-preparation", 33),
    ]


async def test_share_and_top_compare_with_every_letter_mentor(db_engine: AsyncEngine) -> None:
    mentors = [await a_mentor(db_engine) for _ in range(11)]
    for i, mentor in enumerate(mentors):
        await add_session(db_engine, mentor, minutes=10 + i * 10, starts_at=at("2022-04-04"))

    by_id = await figures(db_engine)

    biggest, smallest = by_id[mentors[-1]].figures, by_id[mentors[0]].figures
    assert biggest.share_pct == 16.7  # 120 of 720
    assert biggest.top_pct == 10  # 1 of 11, rounded up
    assert smallest.share_pct is None and smallest.top_pct is None


async def test_one_mentor_s_figures_are_their_audience_figures(db_engine: AsyncEngine) -> None:
    mentors = [await a_mentor(db_engine) for _ in range(11)]
    mentee = await a_mentee(db_engine)
    for i, mentor in enumerate(mentors):
        await add_session(
            db_engine, mentor, mentee=mentee, minutes=10 + i * 10, starts_at=at("2022-04-04")
        )
    by_id = await figures(db_engine)

    async with AsyncSession(db_engine) as session:
        for mentor in (mentors[0], mentors[-1]):
            assert await mentor_figures(session, WINDOW, mentor, now=NOW) == by_id[mentor]
        assert await mentor_figures(session, WINDOW, mentee, now=NOW) is None


async def test_the_rating_is_the_window_s_published_reviews(db_engine: AsyncEngine) -> None:
    rated, unrated = await a_mentor(db_engine), await a_mentor(db_engine)
    for mentor in (rated, unrated):
        await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    for overall, written in ((5, "2022-06-01"), (4, "2022-07-01"), (1, "2021-07-01")):
        await sql(
            db_engine,
            "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
            "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
            "overall_rating, nps_recommend_score, public_review, created_at) "
            "VALUES (:by, :for_, 3, 3, 3, 3, 3, :o, 9, 'Fine.', :at)",
            by=await a_mentee(db_engine),
            for_=rated,
            o=overall,
            at=at(written),
        )

    by_id = await figures(db_engine)

    rating = by_id[rated].figures.rating
    assert rating is not None and (rating.value, rating.count) == (4.5, 2)
    assert by_id[unrated].figures.rating is None


async def test_an_unset_or_unknown_time_zone_falls_back_to_utc(db_engine: AsyncEngine) -> None:
    lagos = await a_mentor(db_engine)
    unknown = await a_mentor(db_engine, timezone="Mars/Olympus")
    for mentor in (lagos, unknown):
        await add_session(db_engine, mentor, starts_at=at("2022-05-31", 23))

    by_id = await figures(db_engine)

    assert not by_id[lagos].zone_fallback and by_id[lagos].figures.months[5] == 1
    assert by_id[unknown].zone_fallback and by_id[unknown].figures.months[4] == 1


async def test_quote_candidates_are_warm_published_reviews_of_a_quotable_length(
    db_engine: AsyncEngine,
) -> None:
    mentor = await a_mentor(db_engine)
    long_enough = "Goodness helped me rewrite my statement of purpose twice. " * 2
    cases = [
        (9, long_enough, at("2022-06-01")),
        (7, long_enough, at("2022-06-01")),
        (10, "Too short.", at("2022-06-01")),
        (10, long_enough.replace("Goodness", "She"), at("2021-06-01")),
    ]
    for score, words, written in cases:
        await sql(
            db_engine,
            "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
            "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
            "overall_rating, nps_recommend_score, public_review, created_at) "
            "VALUES (:by, :for_, 3, 3, 3, 3, 3, 5, :n, :w, :at)",
            by=await a_mentee(db_engine),
            for_=mentor,
            n=score,
            w=words,
            at=written,
        )

    async with AsyncSession(db_engine) as session:
        found = await quote_candidates(session, mentor, WINDOW)

    assert [(q.recommend_score, q.text) for q in found] == [(9, long_enough)]
