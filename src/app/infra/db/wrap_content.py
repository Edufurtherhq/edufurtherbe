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
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import WrapKind
from app.domain.mentor_stats import Window
from app.domain.messages import app_url, tracked
from app.domain.slugs import profile_path
from app.domain.wrap_closings import BODY_MAX_WORDS
from app.domain.wrap_content import (
    ContentError,
    ContentFile,
    FillError,
    LetterValues,
    letter_content,
    over_limit,
    ps_line,
)
from app.domain.wrap_figures import GOAL_STEPS, with_picks
from app.domain.wraps import WrapRuleError
from app.infra.db.models.reviews import Review
from app.infra.db.models.wraps import MentorWrapContent, MentorWrapOverride, WrapEdition
from app.infra.db.review_stats import published
from app.infra.db.wrap_editions import edition_by_key, override_of, overrides
from app.infra.db.wrap_figures import MentorWrap, audience_figures, mentor_figures

__all__ = [
    "LetterRow",
    "Loaded",
    "fill_problem",
    "letter_row",
    "letter_rows",
    "letter_values",
    "load_content",
    "mentor_content",
    "picked",
    "unfilled",
]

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
        doc=wrap.doc,
    )


def _picks(entry: dict[str, Any] | None) -> list[str]:
    return [str(review) for review in (entry or {}).get("quote_review_ids", [])]


def picked(wrap: MentorWrap, entry: dict[str, Any] | None) -> MentorWrap:
    """``wrap`` showing the reviews the team picked in ``entry``
    (`quote_review_ids`, owner 13 Dec), else the newest worth showing. Every
    path from stored words to a letter goes through here, so the reviews
    page, the closings and the load check read one list."""
    return replace(wrap, figures=with_picks(wrap.figures, _picks(entry)))


def fill_problem(
    wrap: MentorWrap, entry: dict[str, Any], year: int, app_base_url: str
) -> str | None:
    """Why ``entry`` does not fill with the mentor's live figures, or ``None``
    when it does. The one check behind both the load and the report, which
    re-runs it on stored words: figures stay live all year, so words that
    filled at load can stop filling later."""
    wrap = picked(wrap, entry)
    try:
        values = letter_values(wrap, year, app_base_url)
        letter_content(entry, values, [])
        # The P.S. fills once goals are set; any goals show whether it can.
        ps_line(entry, values, GOAL_STEPS)
        count = over_limit(entry, values)
    except FillError as unfillable:
        return str(unfillable)
    if count is not None:
        return f"the letter body is {count} words; at most {BODY_MAX_WORDS}, P.S. not counted"
    return None


def unfilled(
    wrap: MentorWrap, entry: dict[str, Any] | None, year: int, app_base_url: str | None
) -> str:
    """Why the mentor's stored words no longer fill, blank when they do or
    there are none: that mentor is shown no letter until the file is fixed
    and loaded again."""
    if entry is None:
        return ""
    if not app_base_url:
        return "unchecked: APP_BASE_URL is not set"
    try:
        return fill_problem(wrap, entry, year, app_base_url) or ""
    except (KeyError, TypeError, ValueError) as unreadable:
        # Words stored under an earlier format: one such row must not stop the rest.
        return f"cannot read the stored words: {unreadable}"


@dataclass(frozen=True, slots=True)
class LetterRow:
    """One letter mentor of an edition, as the report lists them and the
    "your letter is ready" email picks them."""

    wrap: MentorWrap
    override: MentorWrapOverride | None
    entry: dict[str, Any] | None
    #: `unfilled`'s reason, blank when the words fill or there are none.
    unfilled: str

    @property
    def excluded(self) -> bool:
        return bool(self.override and self.override.excluded)

    @property
    def shows(self) -> bool:
        """The mentor is shown a letter: not excluded, with words that fill."""
        return not self.excluded and self.entry is not None and not self.unfilled


def _window(edition: WrapEdition) -> Window:
    return Window(edition.window_start, edition.window_end)


async def letter_rows(
    session: AsyncSession, edition: WrapEdition, *, now: dt.datetime, app_base_url: str | None
) -> list[LetterRow]:
    """Every letter mentor of ``edition``, the most minutes first."""
    wraps = await audience_figures(session, _window(edition), year=edition.year, now=now)
    taken = await overrides(session, edition.id)
    rows = []
    for wrap in wraps:
        entry = await mentor_content(session, edition.id, wrap.mentor_id)
        problem = unfilled(wrap, entry, edition.year, app_base_url)
        rows.append(LetterRow(wrap, taken.get(wrap.mentor_id), entry, problem))
    return rows


async def letter_row(
    session: AsyncSession,
    edition: WrapEdition,
    mentor: UUID,
    *,
    now: dt.datetime,
    app_base_url: str | None,
) -> LetterRow | None:
    """``mentor``'s row as `letter_rows` gives it; ``None`` when they are not
    a letter mentor of ``edition``."""
    wrap = await mentor_figures(session, _window(edition), mentor, year=edition.year, now=now)
    if wrap is None:
        return None
    entry = await mentor_content(session, edition.id, mentor)
    override = await override_of(session, edition.id, mentor)
    return LetterRow(wrap, override, entry, unfilled(wrap, entry, edition.year, app_base_url))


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
    audience = {
        w.mentor_id: w
        for w in await audience_figures(session, _window(edition), year=edition.year, now=now)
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
        # Load only: a pick taken down later is skipped (`shown_reviews`), so
        # it never withholds a letter whose words were already loaded.
        written = {review.id for review in wrap.figures.written}
        for pick in _picks(entry):
            if pick not in written:
                problems.append(
                    f"{where}: quote {pick} has no words, or was written after the window"
                )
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
