"""Every letter mentor's year-end wrap figures, read live (decision 379, #56).

**Every row is chosen by a definition the app already has**: the letter
audience and each mentor's sessions are `held()` in the edition's window
between two counted people (`counted_session()`, so internal and demo
accounts are neither in the audience nor in anyone's share), the
minutes are `counted_minutes()`, the all-time counters are `mentor_stats()`
(the profile's figures), the rating is `window_summary()` and quote candidates
are `published()` reviews. A session's topics are its session type's live
service offerings, or, for a legacy session with none, its free-text topic
mapped through `SERVICE_OFFERINGS`; a session with neither has no topic.

The whole audience is read at once: the share and the top percent compare a
mentor with every other letter mentor, and the audience is a few dozen people.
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

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.mentor_stats import Window
from app.domain.transform.profiles import legacy_offering
from app.domain.wrap_figures import (
    AllTime,
    Held,
    LetterFigures,
    letter_figures,
    months_between,
    rating,
    share_pct,
    tally,
    top_pct,
    topic_shares,
)
from app.infra.db.analytics_scope import counted_session
from app.infra.db.models.mentoring import ServiceOffering, SessionTypeOffering
from app.infra.db.models.reviews import Review
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User
from app.infra.db.offerings import live_offering
from app.infra.db.predicates import LIVE, during
from app.infra.db.review_stats import published, window_summary
from app.infra.db.session_stats import counted_minutes, held, mentor_stats

__all__ = [
    "MentorWrap",
    "QuoteCandidate",
    "audience_figures",
    "counted",
    "held_rows",
    "mentor_figures",
    "offerings",
    "quote_candidates",
    "zone_of",
]

UTC = ZoneInfo("UTC")
#: A quote the PM may pick: a published review this long, this warm.
QUOTE_LENGTH = (60, 400)
QUOTE_MIN_RECOMMEND = 8


@dataclass(frozen=True, slots=True)
class MentorWrap:
    """One letter mentor: who they are, and their figures."""

    mentor_id: UUID
    first_name: str | None
    handle: str | None
    member_since: dt.datetime
    #: The time zone months and weekdays were counted in.
    zone: ZoneInfo
    #: Their time zone was unset or unknown, so UTC was used.
    zone_fallback: bool
    figures: LetterFigures


def zone_of(name: str | None) -> tuple[ZoneInfo, bool]:
    try:
        return (ZoneInfo(name), name == "UTC") if name else (UTC, True)
    except ZoneInfoNotFoundError, ValueError:
        return UTC, True


def counted(window: Window | None) -> tuple[Any, ...]:
    """The one filter for a letter mentor's sessions: held in the window (all
    time for ``None``), between counted people, the mentor not deleted."""
    return (held(Session.mentor_id, window), counted_session(), LIVE)


async def _minutes(session: AsyncSession, window: Window) -> dict[UUID, int]:
    """Every letter mentor's minutes in the window: what the share and the
    top percent compare, summed in the database."""
    rows = await session.execute(
        select(Session.mentor_id, func.coalesce(func.sum(counted_minutes()), 0))
        .join(User, User.id == Session.mentor_id)
        .where(*counted(window))
        .group_by(Session.mentor_id)
    )
    return {mentor: int(total) for mentor, total in rows.all()}


async def held_rows(
    session: AsyncSession, window: Window, only: UUID | None = None
) -> dict[UUID, list[Held]]:
    """Every held session in the window, by mentor, with its topics; with
    ``only``, that mentor's alone."""
    mine = () if only is None else (Session.mentor_id == only,)
    rows = (
        await session.execute(
            select(
                Session.mentor_id,
                Session.mentee_id,
                Session.starts_at,
                counted_minutes(),
                Session.session_type_id,
                Session.topic,
            )
            .join(User, User.id == Session.mentor_id)
            .where(*counted(window), *mine)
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
    session: AsyncSession, window: Window, *, now: dt.datetime
) -> list[MentorWrap]:
    """Every letter mentor (a held session in ``window``) and their figures,
    the most minutes first. ``now`` ends the months-on-platform count, at the
    window's end at most."""
    wraps = await _figures(session, window, now=now, only=None)
    return sorted(wraps, key=lambda w: (-w.figures.minutes, str(w.mentor_id)))


async def mentor_figures(
    session: AsyncSession, window: Window, mentor: UUID, *, now: dt.datetime
) -> MentorWrap | None:
    """One mentor's figures, as `audience_figures` gives them; ``None`` when
    they are not a letter mentor. Only their own counters are read beyond the
    window's per-mentor totals, which the share and the top percent need whole."""
    wraps = await _figures(session, window, now=now, only=mentor)
    return wraps[0] if wraps else None


async def _figures(
    session: AsyncSession, window: Window, *, now: dt.datetime, only: UUID | None
) -> list[MentorWrap]:
    by_mentor = await held_rows(session, window, only)
    chosen = list(by_mentor)
    if not chosen:
        return []
    names, order = await offerings(session)
    people = {
        row.id: row
        for row in (
            await session.execute(
                select(User.id, User.first_name, User.slug, User.timezone, User.created_at).where(
                    User.id.in_(chosen)
                )
            )
        ).all()
    }
    if only is None:
        minutes = {mentor: sum(row.minutes for row in rows) for mentor, rows in by_mentor.items()}
    else:
        minutes = await _minutes(session, window)
    everyone = sum(minutes.values())
    until = min(now, window.until)
    wraps = []
    for mentor in chosen:
        rows = by_mentor[mentor]
        person = people[mentor]
        zone, fallback = zone_of(person.timezone)
        counts = tally(rows, zone)
        profile = await mentor_stats(session, mentor)
        count, mean = (await session.execute(select(*window_summary(mentor, window)))).one()
        figures = letter_figures(
            counts,
            all_time=AllTime(
                months=months_between(person.created_at, until),
                mentees=int(profile["mentees_mentored"]),
                sessions=int(profile["completed_sessions"]),
            ),
            share=share_pct(minutes[mentor], everyone),
            top=top_pct(mentor, minutes),
            topics=topic_shares(counts, names, order),
            reviews=rating(int(count), mean),
        )
        wraps.append(
            MentorWrap(
                mentor_id=mentor,
                first_name=person.first_name,
                handle=person.slug,
                member_since=person.created_at,
                zone=zone,
                zone_fallback=fallback,
                figures=figures,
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
    a recommend score of 8 or more, written in ``window`` as the rating's
    reviews are, the warmest and newest first. For the
    team's report only; the letter carries the PM's picks."""
    low, high = QUOTE_LENGTH
    rows = await session.execute(
        select(Review.id, Review.nps_recommend_score, Review.public_review, Review.created_at)
        .where(
            published(mentor),
            during(Review.created_at, window),
            func.char_length(Review.public_review).between(low, high),
            Review.nps_recommend_score >= QUOTE_MIN_RECOMMEND,
        )
        .order_by(Review.nps_recommend_score.desc(), Review.created_at.desc())
    )
    return [QuoteCandidate(*row) for row in rows.all()]
