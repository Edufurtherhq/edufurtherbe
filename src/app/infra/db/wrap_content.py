"""Loading the PM's content file, and reading it back (decision 379).

`load_content` checks what only the database knows: every mentor is in the
letter audience, every review named is a `published()` review of that mentor
(of any mentor for the Platform wrap), and every mentor's letter fills with
their live figures, so a line naming a hidden share is refused now rather
than when the mentor opens it. **One refusal refuses the whole file**, with
every reason; nothing is written. Otherwise the edition's rows are replaced in
full, in the caller's transaction, under the edition's row lock.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import WrapKind
from app.domain.mentor_stats import Window
from app.domain.messages import app_url, tracked
from app.domain.slugs import profile_path
from app.domain.wrap_content import (
    ContentError,
    ContentFile,
    FillError,
    LetterValues,
    letter_content,
    ps_line,
)
from app.domain.wrap_figures import GOAL_STEPS
from app.domain.wraps import WrapRuleError
from app.infra.db.models.reviews import Review
from app.infra.db.models.wraps import MentorWrapContent
from app.infra.db.review_stats import published
from app.infra.db.wrap_editions import edition_by_key
from app.infra.db.wrap_figures import MentorWrap, audience_figures

__all__ = ["Loaded", "fill_problem", "letter_values", "load_content", "mentor_content"]

#: The carousel's and the post's link tags (PRD 32, "LinkedIn carousel").
PROFILE_SOURCE = "linkedin"
PROFILE_MEDIUM = "social"
PROFILE_CONTENT = "carousel"


def letter_values(wrap: MentorWrap, year: int, app_base_url: str) -> LetterValues:
    """What one mentor's placeholders fill from. `FillError` when they have
    no first name or no handle, which their letter cannot do without."""
    if not wrap.first_name or not wrap.handle:
        raise FillError("has no first name or no profile handle")
    joined = wrap.member_since.astimezone(wrap.zone)
    link = tracked(
        app_url(app_base_url, profile_path(wrap.handle)),
        source=PROFILE_SOURCE,
        medium=PROFILE_MEDIUM,
        campaign=f"mentor_wrap_{year}",
        content=PROFILE_CONTENT,
    )
    return LetterValues(
        first_name=wrap.first_name,
        figures=wrap.figures,
        member_since=(joined.year, joined.month),
        profile_link=link,
    )


def fill_problem(
    wrap: MentorWrap, entry: dict[str, Any], year: int, app_base_url: str
) -> str | None:
    """Why ``entry`` does not fill with the mentor's live figures, or ``None``
    when it does. The one check behind both the load and the report, which
    re-runs it on stored words: figures stay live all year, so words that
    filled at load can stop filling later."""
    try:
        values = letter_values(wrap, year, app_base_url)
        letter_content(entry, values, [])
        # The P.S. fills once goals are set; any goals show whether it can.
        ps_line(entry, values, GOAL_STEPS)
    except FillError as unfillable:
        return str(unfillable)
    return None


@dataclass(frozen=True, slots=True)
class Loaded:
    mentors: int
    #: Letter mentors the file has no entry for; they get no letter.
    without_entry: list[UUID]


async def _published_reviews(session: AsyncSession, ids: Sequence[UUID]) -> dict[UUID, UUID]:
    """Of ``ids``, the published reviews, each to the mentor it is about."""
    if not ids:
        return {}
    rows = await session.execute(
        select(Review.id, Review.reviewed_for).where(
            Review.id.in_(ids), published(Review.reviewed_for)
        )
    )
    found: dict[UUID, UUID] = {}
    for review, mentor in rows.all():
        found[review] = mentor
    return found


async def load_content(
    session: AsyncSession,
    key: str,
    parsed: ContentFile,
    *,
    app_base_url: str,
    now: dt.datetime,
) -> Loaded:
    """Replace edition ``key``'s words with ``parsed``'s; `ContentError` with
    every reason, writing nothing, when any check fails."""
    edition = await edition_by_key(session, key, lock=True)
    if edition is None or edition.kind != WrapKind.MENTOR_LETTER:
        raise WrapRuleError(f"no mentor letter edition {key!r}")
    window = Window(edition.window_start, edition.window_end)
    audience = {
        w.mentor_id: w for w in await audience_figures(session, window, year=edition.year, now=now)
    }
    named = [r for mentor in parsed.mentors for r in parsed.review_ids(mentor)]
    reviews = await _published_reviews(session, [*named, *parsed.platform_review_ids()])

    problems: list[str] = []
    for mentor, entry in parsed.mentors.items():
        where = f"mentor {mentor}"
        wrap = audience.get(mentor)
        if wrap is None:
            problems.append(f"{where}: not in the letter audience for {key}")
            continue
        for review in parsed.review_ids(mentor):
            if reviews.get(review) != mentor:
                problems.append(f"{where}: review {review} is not a published review of theirs")
        unfillable = fill_problem(wrap, entry, edition.year, app_base_url)
        if unfillable is not None:
            problems.append(f"{where}: {unfillable}")
    for review in parsed.platform_review_ids():
        if review not in reviews:
            problems.append(f"platform: review {review} is not a published review")
    if problems:
        raise ContentError(problems)

    await session.execute(
        delete(MentorWrapContent).where(MentorWrapContent.edition_id == edition.id)
    )
    session.add_all(
        MentorWrapContent(
            edition_id=edition.id,
            mentor_id=mentor,
            content=entry,
            content_version=parsed.content_version,
        )
        for mentor, entry in parsed.mentors.items()
    )
    edition.content = parsed.edition
    edition.content_version = parsed.content_version
    await session.flush()
    return Loaded(
        mentors=len(parsed.mentors),
        without_entry=sorted(set(audience) - set(parsed.mentors), key=str),
    )


async def mentor_content(
    session: AsyncSession, edition: UUID, mentor: UUID
) -> dict[str, Any] | None:
    """The mentor's stored words for the edition, or ``None`` with none."""
    content: dict[str, Any] | None = await session.scalar(
        select(MentorWrapContent.content).where(
            MentorWrapContent.edition_id == edition, MentorWrapContent.mentor_id == mentor
        )
    )
    return content
