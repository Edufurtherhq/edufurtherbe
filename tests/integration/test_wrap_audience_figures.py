"""Every letter mentor's wrap figures, read from the database (decision 379)."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import (
    add_session,
    add_session_type,
    make_public_mentor,
    status_event,
)

from app.domain.mentor_stats import Window
from app.domain.wrap_scenes import scenes
from app.domain.wraps import effective_flags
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
YEAR = 2022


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
        return {w.mentor_id: w for w in await audience_figures(session, WINDOW, year=YEAR, now=NOW)}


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
    # Eleven sessions: active, so the share shows.
    for day in range(1, 12):
        await add_session(db_engine, real, minutes=60, starts_at=at(f"2022-05-{day:02d}"))
    await add_session(db_engine, real, mentee=demo_mentee, minutes=60, starts_at=at("2022-05-25"))
    await add_session(db_engine, internal, minutes=120, starts_at=at("2022-05-04"))
    by_id = await figures(db_engine)

    assert set(by_id) == {real}
    assert by_id[real].figures.sessions == 11
    assert by_id[real].figures.share_pct == 100.0


async def test_all_time_figures_leave_out_sessions_with_internal_accounts(
    db_engine: AsyncEngine,
) -> None:
    mentor = await a_mentor(db_engine)
    ada, demo = await a_mentee(db_engine), await a_mentee(db_engine, domain=DEMO_DOMAIN)
    await add_session(db_engine, mentor, mentee=ada, starts_at=at("2022-03-02"))
    await add_session(db_engine, mentor, mentee=ada, starts_at=at("2021-06-01"))
    # With a demo mentee, held and waited for, all before the real first one.
    await add_session(db_engine, mentor, mentee=demo, starts_at=at("2021-04-01"))
    await add_session(
        db_engine, mentor, mentee=demo, status="no_show", mentee_attendance="no_show",
        starts_at=at("2021-03-15"),
    )  # fmt: skip

    f = (await figures(db_engine))[mentor].figures

    assert (f.all_time.sessions, f.all_time.mentees) == (2, 1)
    assert f.first_session_date == dt.date(2021, 6, 1)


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


async def test_the_share_compares_minutes_and_shows_to_an_active_mentor_only(
    db_engine: AsyncEngine,
) -> None:
    """The handoff compares no mentor with another: no top percent, and the
    share (of everyone's minutes) for an active mentor alone."""
    active, light, small = [await a_mentor(db_engine) for _ in range(3)]
    for day in range(1, 12):
        await add_session(db_engine, active, minutes=40, starts_at=at(f"2022-04-{day:02d}"))
    await add_session(db_engine, light, minutes=400, starts_at=at("2022-04-04"))
    await add_session(db_engine, small, minutes=10, starts_at=at("2022-04-04"))
    # A no-show adds no minutes to either side of the share.
    await add_session(
        db_engine, active, minutes=90, status="no_show", mentee_attendance="no_show",
        starts_at=at("2022-04-20"),
    )  # fmt: skip

    by_id = await figures(db_engine)

    assert by_id[active].doc.tier == "active" and by_id[light].doc.tier == "light"
    assert by_id[active].figures.share_pct == 51.8  # 440 of 850
    assert by_id[light].figures.share_pct is None  # 47%, but light
    assert by_id[small].figures.share_pct is None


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
            mine = await mentor_figures(session, WINDOW, mentor, year=YEAR, now=NOW)
            assert mine == by_id[mentor]
        assert await mentor_figures(session, WINDOW, mentee, year=YEAR, now=NOW) is None


async def test_the_rating_is_every_published_review_before_the_window_ends(
    db_engine: AsyncEngine,
) -> None:
    """Owner, 12 Dec: a review is of the mentor's work, so an earlier year's
    counts; one written after the edition's window does not."""
    rated, unrated = await a_mentor(db_engine), await a_mentor(db_engine)
    for mentor in (rated, unrated):
        await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    for overall, written in (
        (5, "2022-06-01"), (4, "2022-07-01"), (3, "2021-07-01"), (1, "2023-01-01")
    ):  # fmt: skip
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
    assert rating is not None and (rating.value, rating.count) == (4.0, 3)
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
        (10, long_enough.replace("Goodness", "Later"), at("2023-01-01", 0)),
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

    assert [(q.recommend_score, q.text) for q in found] == [
        (10, long_enough.replace("Goodness", "She")),
        (9, long_enough),
    ]


async def test_a_session_the_mentee_missed_counts_nowhere_in_the_letter(
    db_engine: AsyncEngine,
) -> None:
    """Owner, 15 Dec: completed sessions only, reversing 12 Dec. A no-show the
    mentor attended adds no session, month, day, date or all-time count."""
    mentor = await a_mentor(db_engine)
    ada, bo = await a_mentee(db_engine), await a_mentee(db_engine)
    await add_session(db_engine, mentor, mentee=ada, minutes=60, starts_at=at("2022-03-02"))
    await add_session(
        db_engine, mentor, mentee=bo, minutes=45, status="no_show",
        mentee_attendance="no_show", starts_at=at("2022-04-05"),
    )  # fmt: skip
    # Before the window, the mentor waiting: not the first session either.
    await add_session(
        db_engine, mentor, status="no_show", mentee_attendance="no_show",
        starts_at=at("2021-11-03"),
    )  # fmt: skip

    f = (await figures(db_engine))[mentor].figures

    assert (f.sessions, f.minutes, f.mentees, f.returning) == (1, 60, 1, 0)
    assert f.months[2] == 1 and f.months[3] == 0 and f.active_months == 1
    assert f.session_dates == [dt.date(2022, 3, 2)]
    assert (f.all_time.sessions, f.all_time.mentees) == (1, 1)
    assert f.first_session_date == dt.date(2022, 3, 2)


async def test_a_top_topic_tie_goes_to_the_topic_with_more_bookings(
    db_engine: AsyncEngine,
) -> None:
    """Owner, 15 Dec: on a tie in completed sessions, more bookings of any
    outcome win, a cancelled one included (Gbenga: Scholarships)."""
    mentor = await a_mentor(db_engine)
    legacy = {"Statement of Purpose": [], "Scholarship application": []}
    for ids in legacy.values():
        for day in (2, 3):
            ids.append(await add_session(db_engine, mentor, starts_at=at(f"2022-03-0{day}")))
    # The quiz order would pick Document preparation; a cancelled booking and
    # a mentee no-show tip it to Scholarships, and neither counts as a session.
    rows = legacy["Scholarship application"]
    rows.append(
        await add_session(db_engine, mentor, status="cancelled", starts_at=at("2022-03-04"))
    )
    rows.append(
        await add_session(
            db_engine, mentor, status="no_show", mentee_attendance="no_show",
            starts_at=at("2022-03-05"),
        )
    )  # fmt: skip
    for topic, ids in legacy.items():
        await sql(
            db_engine,
            "UPDATE sessions SET session_type_id = NULL, topic = :t WHERE id = ANY(:ids)",
            t=topic,
            ids=ids,
        )

    top = (await figures(db_engine))[mentor].figures.top_topic

    assert top is not None
    assert (top.key, top.sessions) == ("scholarships-financial-aid", 2)


async def test_a_mentee_no_show_alone_does_not_make_a_letter_mentor(
    db_engine: AsyncEngine,
) -> None:
    mentor = await a_mentor(db_engine)
    await add_session(
        db_engine, mentor, status="no_show", mentee_attendance="no_show",
        starts_at=at("2022-04-05"),
    )  # fmt: skip

    assert mentor not in await figures(db_engine)


async def review(
    engine: AsyncEngine, mentor: UUID, words: str, written: str, overall: int = 5, nps: int = 9
) -> None:
    await sql(
        engine,
        "INSERT INTO reviews (reviewed_by, reviewed_for, communication_rating, "
        "knowledge_rating, practicality_rating, support_rating, valuable_rating, "
        "overall_rating, nps_recommend_score, public_review, created_at) "
        "VALUES (:by, :for_, 3, 3, 3, 3, 3, :o, :nps, :w, :at)",
        by=await a_mentee(engine),
        for_=mentor,
        o=overall,
        nps=nps,
        w=words,
        at=at(written),
    )


async def test_the_reviews_are_the_four_newest_worth_showing_with_the_reviewer_first_name(
    db_engine: AsyncEngine,
) -> None:
    mentor = await a_mentor(db_engine)
    await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    await review(db_engine, mentor, "First was a clear and kind session.", "2022-02-01")
    await review(
        db_engine, mentor, "Second was a clear and kind session.", "2022-03-01", overall=4, nps=7
    )
    await review(db_engine, mentor, "  ", "2022-09-01")
    await review(db_engine, mentor, "", "2022-10-01")
    await review(db_engine, mentor, " Third was a clear and kind session. ", "2022-05-01")
    await review(db_engine, mentor, "Fourth was a clear and kind session.", "2022-06-01")
    await review(db_engine, mentor, "Last year was a clear and kind session.", "2021-12-01")
    await review(db_engine, mentor, "Next year was a clear and kind session.", "2023-01-01")

    reviews = (await figures(db_engine))[mentor].figures.reviews

    # Each names its review, as a quote does; the API test matches one to its row.
    assert len({UUID(r.id) for r in reviews}) == 4
    assert [
        (r.text, r.stars, r.written_on, r.mentee_first_name, r.recommend_score) for r in reviews
    ] == [
        ("Fourth was a clear and kind session.", 5.0, dt.date(2022, 6, 1), "Ada", 9),
        ("Third was a clear and kind session.", 5.0, dt.date(2022, 5, 1), "Ada", 9),
        ("Second was a clear and kind session.", 4.0, dt.date(2022, 3, 1), "Ada", 7),
        ("First was a clear and kind session.", 5.0, dt.date(2022, 2, 1), "Ada", 9),
    ]


async def test_a_mentor_reviewed_only_in_an_earlier_year_gets_the_reviews_scene(
    db_engine: AsyncEngine,
) -> None:
    mentor = await a_mentor(db_engine)
    await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    await review(db_engine, mentor, "Helped me choose my schools wisely.", "2021-09-15", overall=4)

    wrap = (await figures(db_engine))[mentor]

    assert [(r.text, r.written_on) for r in wrap.figures.reviews] == [
        ("Helped me choose my schools wisely.", dt.date(2021, 9, 15))
    ]
    rating = wrap.figures.rating
    assert rating is not None and (rating.value, rating.count) == (4.0, 1)
    assert "reviews" in scenes(wrap.figures, wrap.doc, effective_flags({}))


async def test_the_joining_badge_is_by_first_approval_else_joining_the_platform(
    db_engine: AsyncEngine,
) -> None:
    early, late, unrecorded = [
        await make_public_mentor(db_engine, f"wrap-joined-{uuid4()}") for _ in range(3)
    ]
    for mentor in (early, late, unrecorded):
        await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    # Re-approved in the edition's year: the first approval counts.
    for mentor, when in ((early, "2020-02-01"), (early, "2022-03-01"), (late, "2021-01-05")):
        await status_event(db_engine, mentor, "approved", by=None, at=at(when))
    await sql(
        db_engine,
        "UPDATE users SET created_at = :at WHERE id = :u",
        at=at("2022-02-01"),
        u=unrecorded,
    )

    by_id = await figures(db_engine)

    assert by_id[early].doc.stamps[0].key == "founding_mentor"
    assert by_id[late].doc.stamps[0].key == "early_believer"
    # No approval on record: when the account was made.
    assert by_id[unrecorded].doc.stamps[0].key == "class_of"


async def test_member_since_is_the_first_approval_like_the_joining_stamp(
    db_engine: AsyncEngine,
) -> None:
    # Signed up one year, approved the next: mentoring starts at approval, so
    # the member-since page, its months and the stamp all say the same date.
    mentor = await make_public_mentor(db_engine, f"wrap-since-{uuid4()}")
    await add_session(db_engine, mentor, starts_at=at("2022-04-04"))
    await sql(
        db_engine, "UPDATE users SET created_at = :at WHERE id = :u", at=at("2020-07-25"), u=mentor
    )
    await status_event(db_engine, mentor, "approved", by=None, at=at("2021-01-04"))

    wrap = (await figures(db_engine))[mentor]

    assert wrap.member_since == at("2021-01-04")
    # 4 Jan 2021 to 18 Dec 2022 (NOW): 23 whole months, not 28 from sign-up.
    assert wrap.figures.all_time.months == 23
    assert (wrap.doc.stamps[0].key, wrap.doc.stamps[0].sub) == ("early_believer", "Joined 2021")


async def test_archetypes_rank_every_active_mentor_and_light_ones_by_family(
    db_engine: AsyncEngine,
) -> None:
    steady = await a_mentor(db_engine)
    anchor = await a_mentor(db_engine)
    light = await make_public_mentor(db_engine, f"wrap-light-{uuid4()}")
    await add_session_type(db_engine, light, service_offering="test-preparation")
    for month in range(1, 13):
        await add_session(db_engine, steady, starts_at=at(f"2022-{month:02d}-03"))
    # Five mentees, three sessions each: first on sessions and on returning.
    mentees = [await a_mentee(db_engine) for _ in range(5)]
    for day in range(1, 16):
        await add_session(
            db_engine, anchor, mentee=mentees[day % 5], starts_at=at(f"2022-05-{day:02d}")
        )
    await add_session(db_engine, light, starts_at=at("2022-05-03"))

    by_id = await figures(db_engine)

    assert by_id[anchor].doc.archetype is not None
    assert by_id[anchor].doc.archetype.key == "anchor"
    assert by_id[steady].doc.archetype is not None
    assert by_id[steady].doc.archetype.key == "steady_hand"
    assert by_id[light].doc.tier == "light"
    assert by_id[light].doc.archetype is not None
    assert by_id[light].doc.archetype.key == "wordsmith"
