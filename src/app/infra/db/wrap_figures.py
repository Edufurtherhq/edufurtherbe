"""Every letter mentor's year-end wrap figures, read live (decision 379, #56).

**Every row is chosen by a definition the app already has**: the letter
audience and each mentor's sessions are `held()` in the edition's window
between two counted people (`counted_session()`, so internal and demo
accounts are neither in the audience nor in anyone's share), the
minutes are `counted_minutes()`, the all-time counters are `held()`
between counted people too (the profile's figures count every account, so
they differ for a mentor an internal account booked), the rating is
`window_summary()` and quote candidates are `published()` reviews, **every
one written before the window ends, any year** (`reviews_window()`; owner,
12 Dec: a review is of the mentor's work), where every other figure is the
window's. A session's topics are its session type's live
service offerings, or, for a legacy session with none, its free-text topic
mapped through `SERVICE_OFFERINGS`; a session with neither has no topic.

**A letter counts completed sessions only** (owner, 15 Dec, reversing the
12 Dec rule that counted the mentee no-shows the mentor attended): sessions,
months, days, badges and all time alike. A booking of any outcome counts in
one place, the top topic's tie-break (`booked_topics`).
The tier and archetype (`domain.wrap_badges`) rank a mentor against every
active letter mentor, so one mentor's letter reads the whole window's rows.

The whole audience is read at once: the share and the archetype measure a
mentor against every other letter mentor, and the audience is a few dozen
people.
Reading one mentor's letter reads the same rows, so the letter and the report
cannot disagree. Nothing here writes.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MentorStatusType
from app.domain.mentor_stats import Window
from app.domain.transform.profiles import legacy_offering
from app.domain.wrap_badges import WrapDoc, archetypes, standing, tier, wrap_doc
from app.domain.wrap_figures import (
    AllTime,
    Held,
    LetterFigures,
    WrittenReview,
    canonical_bookings,
    letter_figures,
    months_between,
    rating,
    share_pct,
    tally,
)
from app.infra.db.analytics_scope import counted_session
from app.infra.db.models.mentoring import (
    MentorStatusEvent,
    ServiceOffering,
    SessionTypeOffering,
)
from app.infra.db.models.reviews import Review
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User
from app.infra.db.offerings import live_offering
from app.infra.db.predicates import LIVE, during
from app.infra.db.review_authors import with_author
from app.infra.db.review_stats import published, review_value, window_summary
from app.infra.db.session_stats import counted_minutes, held

__all__ = [
    "REVIEWS_SINCE",
    "MentorWrap",
    "QuoteCandidate",
    "audience_figures",
    "booked_topics",
    "counted",
    "held_rows",
    "mentor_figures",
    "offerings",
    "over_sessions",
    "quote_candidates",
    "reviews_window",
    "written_reviews",
    "zone_of",
]

UTC = ZoneInfo("UTC")
#: A quote the PM may pick: a published review this long, this warm.
QUOTE_LENGTH = (60, 400)
QUOTE_MIN_RECOMMEND = 8
#: Before any review: `reviews_window()`'s open start.
REVIEWS_SINCE = dt.datetime(2000, 1, 1, tzinfo=dt.UTC)


def reviews_window(window: Window) -> Window:
    """The reviews a letter counts: every one written before ``window``
    ends, whatever year (owner, 12 Dec), so the rating, the written reviews
    and the quote candidates agree."""
    return Window(REVIEWS_SINCE, window.until)


@dataclass(frozen=True, slots=True)
class MentorWrap:
    """One letter mentor: who they are, and their figures."""

    mentor_id: UUID
    first_name: str | None
    handle: str | None
    #: The first approval, else the account's creation: when they began
    #: mentoring, as the letter's "has mentored on EduFurther since" says.
    member_since: dt.datetime
    #: The time zone months and weekdays were counted in.
    zone: ZoneInfo
    #: Their time zone was unset or unknown, so UTC was used.
    zone_fallback: bool
    figures: LetterFigures
    #: The tier, archetype, badges and slide rules.
    doc: WrapDoc


def zone_of(name: str | None) -> tuple[ZoneInfo, bool]:
    try:
        return (ZoneInfo(name), name == "UTC") if name else (UTC, True)
    except ZoneInfoNotFoundError, ValueError:
        return UTC, True


def counted(window: Window | None) -> tuple[Any, ...]:
    """The one filter for a letter mentor's sessions: held in the window (all
    time for ``None``), between counted people, the mentor not deleted."""
    return (held(Session.mentor_id, window), counted_session(), LIVE)


def over_sessions(chosen: tuple[Any, ...], *columns: Any) -> Select[Any]:
    """``columns`` over the sessions ``chosen`` keeps. A filter ending in `LIVE`,
    as `counted` does, reads the mentor's row, so the join is always here."""
    return (
        select(*columns)
        .select_from(Session)
        .join(User, User.id == Session.mentor_id)
        .where(*chosen)
    )


async def held_rows(
    session: AsyncSession, window: Window, only: UUID | None = None
) -> dict[UUID, list[Held]]:
    """Every held session in the window, by mentor, with its topics; with
    ``only``, that mentor's alone."""
    return await _rows(session, counted(window), only)


async def booked_topics(
    session: AsyncSession, window: Window, only: UUID | None = None
) -> dict[UUID, dict[str, int]]:
    """Bookings per canonical topic, by mentor: every session in the window of
    any outcome, between counted people (owner, 15 Dec: the top topic's tie-break)."""
    booked = (during(Session.starts_at, window), counted_session(), LIVE)
    rows = await _rows(session, booked, only)
    return {mentor: canonical_bookings(r.topics for r in mine) for mentor, mine in rows.items()}


async def _rows(
    session: AsyncSession, chosen: tuple[Any, ...], only: UUID | None
) -> dict[UUID, list[Held]]:
    mine = () if only is None else (Session.mentor_id == only,)
    rows = (
        await session.execute(
            over_sessions(
                (*chosen, *mine),
                Session.mentor_id,
                Session.mentee_id,
                Session.starts_at,
                counted_minutes(),
                Session.session_type_id,
                Session.topic,
            )
        )
    ).all()
    types = {row.session_type_id for row in rows if row.session_type_id is not None}
    covers: dict[UUID, list[str]] = defaultdict(list)
    if types:
        offered = await session.execute(
            select(SessionTypeOffering.session_type_id, ServiceOffering.slug)
            .join(ServiceOffering, ServiceOffering.id == SessionTypeOffering.service_offering_id)
            .where(SessionTypeOffering.session_type_id.in_(types), live_offering())
        )
        for type_id, slug in offered.all():
            covers[type_id].append(slug)
    by_mentor: dict[UUID, list[Held]] = defaultdict(list)
    for mentor_id, mentee_id, starts_at, minutes, type_id, topic in rows:
        topics = tuple(covers.get(type_id, ()))
        if not topics and (legacy := legacy_offering(topic)) is not None:
            topics = (legacy,)
        by_mentor[mentor_id].append(Held(mentee_id, starts_at, int(minutes or 0), topics))
    return by_mentor


async def offerings(session: AsyncSession) -> tuple[dict[str, str], list[str]]:
    """Every live offering's display name, and the platform's order."""
    rows = (
        await session.execute(
            select(ServiceOffering.slug, ServiceOffering.display_name)
            .where(live_offering())
            .order_by(ServiceOffering.sort_order, ServiceOffering.display_name)
        )
    ).all()
    pairs = [(str(slug), str(name)) for slug, name in rows]
    return dict(pairs), [slug for slug, _ in pairs]


async def audience_figures(
    session: AsyncSession, window: Window, *, year: int, now: dt.datetime
) -> list[MentorWrap]:
    """Every letter mentor (a held session in ``window``) and their figures,
    the most minutes first. ``now`` ends the months-on-platform count, at the
    window's end at most; ``year`` is the edition's, for the joining badge."""
    wraps = await _figures(session, window, year=year, now=now, only=None)
    return sorted(wraps, key=lambda w: (-w.figures.minutes, str(w.mentor_id)))


async def mentor_figures(
    session: AsyncSession, window: Window, mentor: UUID, *, year: int, now: dt.datetime
) -> MentorWrap | None:
    """One mentor's figures, as `audience_figures` gives them; ``None`` when
    they are not a letter mentor. The window's rows are read whole, since the
    share and the archetype compare every letter mentor;
    only this mentor's own counters are read beyond them."""
    wraps = await _figures(session, window, year=year, now=now, only=mentor)
    return wraps[0] if wraps else None


async def _all_time(session: AsyncSession, mentor: UUID) -> tuple[int, int, dt.datetime | None]:
    """All time, between counted people as the window is: `held()` sessions,
    their distinct mentees, and the start of the first."""
    sessions, mentees, first = (
        await session.execute(
            select(
                func.count(),
                func.count(func.distinct(Session.mentee_id)),
                func.min(Session.starts_at),
            ).where(held(mentor, None), counted_session())
        )
    ).one()
    return int(sessions), int(mentees), first


async def _approved_at(session: AsyncSession, mentor: UUID) -> dt.datetime | None:
    """When the mentor was first approved (`mentor_status_events`)."""
    first: dt.datetime | None = await session.scalar(
        select(func.min(MentorStatusEvent.created_at)).where(
            MentorStatusEvent.mentor_user_id == mentor,
            MentorStatusEvent.status_type == MentorStatusType.APPROVED,
        )
    )
    return first


async def written_reviews(
    session: AsyncSession, mentor: UUID, window: Window, zone: ZoneInfo
) -> list[WrittenReview]:
    """Every `published()` review of the mentor with words, written before
    ``window`` ends (`reviews_window()`): the text, its `review_value()` and
    the day it was written, its recommend score, and the reviewer's first name: `with_author()`,
    so it is null for a reviewer who left, as on the public list."""
    rows = await session.execute(
        with_author(
            select(
                Review.id,
                Review.public_review,
                review_value(),
                Review.created_at,
                User.first_name,
                Review.nps_recommend_score,
            )
        )
        .where(
            published(mentor),
            during(Review.created_at, reviews_window(window)),
            func.char_length(func.btrim(Review.public_review)) > 0,
        )
        .order_by(Review.created_at.desc(), Review.id.desc())
    )
    return [
        WrittenReview(
            id=str(review),
            text=text.strip(),
            stars=None if stars is None else float(stars),
            written_on=written.astimezone(zone).date(),
            mentee_first_name=name,
            recommend_score=recommend,
        )
        for review, text, stars, written, name, recommend in rows.all()
    ]


async def _figures(
    session: AsyncSession, window: Window, *, year: int, now: dt.datetime, only: UUID | None
) -> list[MentorWrap]:
    by_mentor = await held_rows(session, window)
    chosen = [m for m in by_mentor if only is None or m == only]
    if not chosen:
        return []
    booked = await booked_topics(session, window, only)
    people = {
        row.id: row
        for row in (
            await session.execute(
                select(User.id, User.first_name, User.slug, User.timezone, User.created_at).where(
                    User.id.in_(list(by_mentor))
                )
            )
        ).all()
    }
    zones = {mentor: zone_of(people[mentor].timezone) for mentor in by_mentor}
    counts = {mentor: tally(rows, zones[mentor][0]) for mentor, rows in by_mentor.items()}
    ranked = archetypes(
        {mentor: standing(c) for mentor, c in counts.items() if tier(c) == "active"}
    )
    minutes = {mentor: c.minutes for mentor, c in counts.items()}
    everyone = sum(minutes.values())
    until = min(now, window.until)
    wraps = []
    for mentor in chosen:
        person, mine = people[mentor], counts[mentor]
        zone, fallback = zones[mentor]
        count, mean = (
            await session.execute(select(*window_summary(mentor, reviews_window(window))))
        ).one()
        sessions, mentees, first = await _all_time(session, mentor)
        # The one "joined" date: mentoring starts at the first approval (the
        # account's creation when none is on record). Member since, its months
        # and the joining stamp all read it, so they cannot disagree.
        approved = await _approved_at(session, mentor) or person.created_at
        all_time = AllTime(
            months=months_between(approved, until),
            mentees=mentees,
            sessions=sessions,
        )
        figures = letter_figures(
            mine,
            all_time=all_time,
            # The handoff's copy makes no comparison with other mentors: no
            # top percent any more, and the share for an active mentor only.
            share=share_pct(minutes[mentor], everyone) if tier(mine) == "active" else None,
            reviews=rating(int(count), mean),
            first_session_date=None if first is None else first.astimezone(zone).date(),
            written=await written_reviews(session, mentor, window, zone),
            booked=booked.get(mentor),
        )
        doc = wrap_doc(
            mine,
            ranked=ranked.get(mentor),
            approved_year=approved.astimezone(zone).year,
            edition_year=year,
        )
        wraps.append(
            MentorWrap(
                mentor_id=mentor,
                first_name=person.first_name,
                handle=person.slug,
                member_since=approved,
                zone=zone,
                zone_fallback=fallback,
                figures=figures,
                doc=doc,
            )
        )
    return wraps


@dataclass(frozen=True, slots=True)
class QuoteCandidate:
    review_id: UUID
    recommend_score: int
    text: str
    created_at: dt.datetime


async def quote_candidates(
    session: AsyncSession, mentor: UUID, window: Window
) -> list[QuoteCandidate]:
    """The mentor's published reviews the PM may quote: 60-400 characters and
    a recommend score of 8 or more, written before ``window`` ends as the
    rating's reviews are (`reviews_window()`), the warmest and newest first. For the
    team's report only; the letter carries the PM's picks."""
    low, high = QUOTE_LENGTH
    rows = await session.execute(
        select(Review.id, Review.nps_recommend_score, Review.public_review, Review.created_at)
        .where(
            published(mentor),
            during(Review.created_at, reviews_window(window)),
            func.char_length(Review.public_review).between(low, high),
            Review.nps_recommend_score >= QUOTE_MIN_RECOMMEND,
        )
        .order_by(Review.nps_recommend_score.desc(), Review.created_at.desc())
    )
    return [QuoteCandidate(*row) for row in rows.all()]
