"""The Platform wrap's figures, read live (decision 379, PRD 32 "Platform figures").

**Every number reuses a definition the app already has.** The sessions,
minutes, mentees, months, weekdays and topics are every letter mentor's own
held sessions (`wrap_figures.held_rows`), added up in `domain.wrap_platform`,
so the platform's year and the letters cannot disagree. Booked is the admin
Analytics' request (`analytics_sessions.requests`: a session asked for, not
made by a move, placed by when it was asked) and the rating is its
`average_rating` over `reviews_written`. Origins are the platform's mentees'
`origin_country_id`, destinations their `mentee_goal_countries`: counted only
where set, so each is a floor. No mentee is named; countries are counts.
Nothing here writes.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import and_, case, func, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import SessionStatus, WrapKind
from app.domain.mentor_stats import Window
from app.domain.sessions import NEVER_AGREED
from app.domain.wrap_figures import rating
from app.domain.wrap_platform import (
    CountryCount,
    PlatformFigures,
    YearCount,
    platform_figures,
    platform_tally,
)
from app.infra.db.analytics_sessions import average_rating, is_request, requests, reviews_written
from app.infra.db.models.mentoring import MenteeGoalCountry, MentorProfile
from app.infra.db.models.reference import Country
from app.infra.db.models.reviews import Review
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User, UserProfile
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.predicates import application_approved, blank
from app.infra.db.public_visibility import mentor_exists, mentor_is_public
from app.infra.db.review_stats import published
from app.infra.db.wrap_editions import edition_by_key
from app.infra.db.wrap_figures import counted, held_rows, offerings, zone_of
from app.infra.db.wrap_letters import edition_block, quotes, seen

__all__ = [
    "BOOKED_WENT_AHEAD",
    "PlatformMentor",
    "booked_went_ahead",
    "in_app_edition",
    "mentee_countries",
    "platform_mentors",
    "platform_payload",
    "platform_viewer",
    "platform_words",
    "platform_year",
    "public_edition",
]

#: For the team's report only: a request that went ahead or still may, set
#: beside every request so the owner can compare the two "booked" counts.
#: Every status but `NEVER_AGREED`.
BOOKED_WENT_AHEAD = tuple(status for status in SessionStatus if status not in NEVER_AGREED)


async def _by_year(session: AsyncSession) -> list[YearCount]:
    """Every year with a request or a held session: held by when it started,
    requests by when they were asked, as each definition places them."""
    year = func.date_part("year", func.timezone("UTC", Session.starts_at))
    held = {
        int(y): int(n)
        for y, n in (
            await session.execute(
                select(year, func.count())
                .join(User, User.id == Session.mentor_id)
                .where(*counted(None))
                .group_by(year)
            )
        ).all()
    }
    asked_year = func.date_part("year", func.timezone("UTC", Session.created_at))
    asked = {
        int(y): int(n)
        for y, n in (
            await session.execute(
                select(asked_year, func.count()).where(is_request()).group_by(asked_year)
            )
        ).all()
    }
    return [
        YearCount(year=y, sessions=held.get(y, 0), sessions_booked=asked.get(y, 0))
        for y in sorted(set(held) | set(asked))
    ]


async def _countries(session: AsyncSession, of: Any, country: Any, who: Any) -> list[CountryCount]:
    """Distinct ``who`` per ``country``, for the rows ``of`` selects; most first."""
    rows = await session.execute(
        select(Country.code, Country.display_name, func.count(func.distinct(who)))
        .join(Country, Country.id == country)
        .where(of)
        .group_by(Country.code, Country.display_name)
        .order_by(func.count(func.distinct(who)).desc(), Country.code)
    )
    return [CountryCount(str(code), str(name), int(n)) for code, name, n in rows.all()]


async def mentee_countries(
    session: AsyncSession, mentees: Any
) -> tuple[list[CountryCount], list[CountryCount]]:
    """Where ``mentees`` (ids, or a select of them) come from, and where they
    aim for: counted only where set, so each is a floor."""
    origins = await _countries(
        session,
        UserProfile.user_id.in_(mentees),
        UserProfile.origin_country_id,
        UserProfile.user_id,
    )
    destinations = await _countries(
        session,
        MenteeGoalCountry.user_id.in_(mentees),
        MenteeGoalCountry.country_id,
        MenteeGoalCountry.user_id,
    )
    return origins, destinations


async def platform_year(
    session: AsyncSession, window: Window
) -> tuple[PlatformFigures, list[UUID]]:
    """The platform's figures over ``window``, and its letter mentors' ids."""
    by_mentor = await held_rows(session, window)
    mentors = list(by_mentor)
    zones = (
        {
            person: zone_of(name)[0]
            for person, name in (
                await session.execute(select(User.id, User.timezone).where(User.id.in_(mentors)))
            ).all()
        }
        if mentors
        else {}
    )
    counted_up = platform_tally((by_mentor[m], zones[m]) for m in mentors)
    mentees = {row.mentee_id for rows in by_mentor.values() for row in rows}
    booked, written, mean = (
        await session.execute(
            select(requests(window), reviews_written(window), average_rating(window))
        )
    ).one()
    names, order = await offerings(session)
    origins, destinations = await mentee_countries(session, mentees)
    figures = platform_figures(
        counted_up,
        sessions_booked=int(booked),
        by_year=await _by_year(session),
        names=names,
        order=order,
        origins=origins,
        destinations=destinations,
        reviews=rating(int(written), mean),
    )
    return figures, mentors


@dataclass(frozen=True, slots=True)
class PlatformMentor:
    """A letter mentor as the Platform wrap shows them: the pins and faces."""

    first_name: str
    country_code: str | None
    country_name: str | None
    avatar_url: str | None
    #: `mentor_is_public()`: the public link may show them.
    public: bool


async def platform_mentors(session: AsyncSession, mentors: list[UUID]) -> list[PlatformMentor]:
    """``mentors`` with a first name, those with a photo first, then by first
    name: where each lives now (``current_country_id``) and their photo. A
    blank name or photo (`blank()`) is never sent: no name is no mentor here,
    no photo is ``None``; nor is a mentor who no longer exists
    (`mentor_exists`), though their sessions still count. ``public`` is `mentor_is_public()`."""
    if not mentors:
        return []
    no_photo = blank(UserProfile.avatar_url)
    rows = await session.execute(
        select(
            User.first_name,
            Country.code,
            Country.display_name,
            case((no_photo, None), else_=UserProfile.avatar_url),
            and_(*mentor_is_public()).label("public"),
        )
        .outerjoin(MentorProfile, MentorProfile.user_id == User.id)
        .outerjoin(UserProfile, UserProfile.user_id == User.id)
        .outerjoin(Country, Country.id == UserProfile.current_country_id)
        .where(User.id.in_(mentors), *mentor_exists(), not_(blank(User.first_name)))
        .order_by(no_photo, User.first_name, User.id)
    )
    return [
        PlatformMentor(str(name), code, country, avatar, bool(public))
        for name, code, country, avatar, public in rows.all()
    ]


async def booked_went_ahead(session: AsyncSession, window: Window) -> int:
    """For the report: requests made in ``window`` that became one of
    `BOOKED_WENT_AHEAD`, each read in its own statement (the outcome chain is
    named by its window)."""
    total = 0
    for status in BOOKED_WENT_AHEAD:
        total += int(await session.scalar(select(requests(window, became=status))) or 0)
    return total


# --------------------------------------------------------------------------
# Who sees which edition, and what it shows
# --------------------------------------------------------------------------


async def platform_viewer(session: AsyncSession, user: UUID) -> bool:
    """``user`` is in the Platform wrap's in-app audience: an approved mentor
    on a live profile (PRD 32, "Platform audience")."""
    found = await session.scalar(
        select(MentorProfile.user_id).where(MentorProfile.user_id == user, *application_approved())
    )
    return found is not None


async def in_app_edition(
    session: AsyncSession, key: str, user: UUID, *, in_preview: bool
) -> tuple[WrapEdition, dict[str, Any]] | None:
    """The platform edition ``key`` and its switches, when ``user`` may see
    it in the app: seen (live or archived, preview only in a preview, and
    switched on), its ``platform_wrap`` on, and ``user`` in the audience."""
    edition = await edition_by_key(session, key)
    if edition is None or edition.kind is not WrapKind.PLATFORM:
        return None
    flags = seen(edition, in_preview=in_preview)
    if flags is None or not flags["platform_wrap"] or not await platform_viewer(session, user):
        return None
    return edition, flags


async def public_edition(
    session: AsyncSession, year: int
) -> tuple[WrapEdition, dict[str, Any]] | None:
    """``year``'s platform edition and its switches, when its public link is
    open: live or archived (never a preview), switched on, and both its
    ``platform_wrap`` and ``platform_public_link`` on."""
    edition = await session.scalar(
        select(WrapEdition).where(WrapEdition.kind == WrapKind.PLATFORM, WrapEdition.year == year)
    )
    if edition is None:
        return None
    flags = seen(edition, in_preview=False)
    if flags is None or not flags["platform_wrap"] or not flags["platform_public_link"]:
        return None
    return edition, flags


async def platform_words(session: AsyncSession, year: int) -> dict[str, Any]:
    """The team's Platform words for ``year``: the ``platform`` section of the
    one content file, loaded with that year's letter edition (`load_content`),
    so the PM keeps one file a year. ``{}`` until it is loaded."""
    content = await session.scalar(
        select(WrapEdition.content).where(
            WrapEdition.kind == WrapKind.MENTOR_LETTER, WrapEdition.year == year
        )
    )
    words: dict[str, Any] = (content or {}).get("platform", {})
    return words


def _quotable(*, public: bool) -> list[Any]:
    """A review the Platform wrap may quote: `published()` for the mentor it
    is about, a mentor still there (`mentor_exists`); on the public link,
    one whose profile is public (`mentor_is_public`)."""
    rule = mentor_is_public() if public else mentor_exists()
    # Its own `users`, never the reviewer's the quote joins: no correlation.
    mentors = (
        select(MentorProfile.user_id)
        .join(User, User.id == MentorProfile.user_id)
        .where(*rule)
        .correlate(None)
    )
    return [published(Review.reviewed_for), Review.reviewed_for.in_(mentors)]


async def platform_payload(
    session: AsyncSession, edition: WrapEdition, flags: dict[str, Any], *, public: bool
) -> dict[str, Any]:
    """The Platform wrap (contract ``WirePlatformWrap``). ``public``: no
    reviewer's first name, and only mentors whose profile is public."""
    window = edition.window
    figures, mentor_ids = await platform_year(session, window)
    people = await platform_mentors(session, mentor_ids)
    words = await platform_words(session, edition.year)
    picked = [str(review) for review in words.get("quote_review_ids", [])]
    voices = await quotes(session, picked, *_quotable(public=public)) if flags["quotes"] else []
    return {
        "edition": edition_block(edition, flags),
        "figures": figures,
        "mentors": [
            {
                "first_name": p.first_name,
                "country_code": p.country_code,
                "country_name": p.country_name,
                "avatar_url": p.avatar_url,
            }
            for p in people
            if p.public or not public
        ],
        "content": {
            "wins": words.get("wins"),
            "wins_line": words.get("wins_line"),
            "shipped_period": words.get("shipped_period"),
            "journeys_line": words.get("journeys_line"),
            "shipped": words.get("shipped", []),
            "quotes": [q | {"first_name": None} if public else q for q in voices],
        },
    }
