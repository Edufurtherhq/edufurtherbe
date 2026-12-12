"""A mentor's wrap letter, read and written (decision 379, PRD 32 "API").

**Every read and write names the caller's own id in its query** (rule 5):
the letter is the one whose content row, override and state row carry
``mentor_id`` = the caller, so no request can reach another mentor's letter
or learn that one exists. A letter is there only when its edition is visible
(`domain.wrap_letters.visible`) and switched on, the mentor is not excluded,
the PM loaded words for them, and they are in the audience; anything else is
"no letter", the one `404`.

Reads never write. Each write is one upsert on ``(mentor_id, edition_id)``,
and an outcome is queued in the same transaction (`enqueue_analytics`).
"""

from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import Insert, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.analytics_events import AnalyticsEvent
from app.domain.enums import WrapKind, WrapStatus
from app.domain.mentor_stats import Window
from app.domain.wrap_badges import WrapDoc
from app.domain.wrap_content import FillError, LetterValues, letter_content, ps_line
from app.domain.wrap_figures import GoalValues
from app.domain.wrap_letters import SHOWN, visible
from app.domain.wrap_scenes import carousel_pages, scenes
from app.domain.wraps import effective_flags
from app.infra.db.models.reviews import Review
from app.infra.db.models.user import User
from app.infra.db.models.wraps import MentorWrapOverride, MentorWrapState, WrapEdition
from app.infra.db.outbox import enqueue_analytics
from app.infra.db.predicates import LIVE
from app.infra.db.review_stats import published
from app.infra.db.wrap_content import letter_values, mentor_content
from app.infra.db.wrap_editions import edition_by_key
from app.infra.db.wrap_figures import MentorWrap, mentor_figures

__all__ = [
    "Letter",
    "current_editions",
    "edition_block",
    "letter_for",
    "letter_payload",
    "patch_state",
    "quotes",
    "seal_letter",
    "seen",
    "set_goals",
    "state_payload",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Letter:
    """One mentor's letter in one edition, as stored and as counted."""

    edition: WrapEdition
    flags: dict[str, Any]
    wrap: MentorWrap
    stored: dict[str, Any]
    hidden: list[str]
    state: MentorWrapState | None


def _window(edition: WrapEdition) -> Window:
    return Window(edition.window_start, edition.window_end)


async def _letter(
    session: AsyncSession,
    edition: WrapEdition,
    flags: dict[str, Any],
    mentor: UUID,
    now: dt.datetime,
) -> Letter | None:
    stored = await mentor_content(session, edition.id, mentor)
    if stored is None:
        return None
    override = await session.scalar(
        select(MentorWrapOverride).where(
            MentorWrapOverride.edition_id == edition.id, MentorWrapOverride.mentor_id == mentor
        )
    )
    if override is not None and override.excluded:
        return None
    wrap = await mentor_figures(session, _window(edition), mentor, year=edition.year, now=now)
    if wrap is None:
        return None
    state = await session.scalar(
        select(MentorWrapState).where(
            MentorWrapState.edition_id == edition.id, MentorWrapState.mentor_id == mentor
        )
    )
    hidden = list(override.hide_scenes) if override is not None else []
    return Letter(edition, flags, wrap, stored, hidden, state)


def seen(edition: WrapEdition, *, in_preview: bool) -> dict[str, Any] | None:
    """The edition's switches, when the request sees it; else ``None``."""
    flags = effective_flags(edition.flags)
    return flags if visible(edition.status, in_preview=in_preview) and flags["enabled"] else None


async def letter_for(
    session: AsyncSession, key: str, mentor: UUID, *, in_preview: bool, now: dt.datetime
) -> Letter | None:
    """``mentor``'s letter in the edition ``key``, or ``None``: no letter."""
    edition = await edition_by_key(session, key)
    if edition is None or edition.kind is not WrapKind.MENTOR_LETTER:
        return None
    flags = seen(edition, in_preview=in_preview)
    return None if flags is None else await _letter(session, edition, flags, mentor, now)


async def quotes(session: AsyncSession, ids: list[str], *about: Any) -> list[dict[str, Any]]:
    """The PM's picks that ``about`` (the review's own rule, such as
    `published()` for one mentor) still admits, in the PM's order, each with
    its reviewer's first name; a review taken down since, or whose reviewer
    left, is dropped."""
    if not ids:
        return []
    rows = await session.execute(
        select(Review.id, Review.public_review, User.first_name, Review.nps_recommend_score)
        .join(User, User.id == Review.reviewed_by)
        .where(
            *about,
            Review.id.in_([UUID(review) for review in ids]),
            LIVE,
            User.first_name.is_not(None),
        )
    )
    found = {str(row.id): row for row in rows.all()}
    return [
        {
            "review_id": review,
            "text": found[review].public_review,
            "first_name": found[review].first_name,
            "recommend_score": found[review].nps_recommend_score,
        }
        for review in ids
        if review in found
    ]


def edition_block(edition: WrapEdition, flags: dict[str, Any]) -> dict[str, Any]:
    """The edition as a letter or the Platform wrap shows it (``WireWrapEdition``)."""
    return {
        "key": edition.key,
        "year": edition.year,
        "design_version": edition.design_version,
        "window_start": edition.window_start,
        "window_end": edition.window_end,
        "letter_date": edition.live_at or edition.window_end,
        "flags": {name: value for name, value in flags.items() if name != "scenes"},
    }


def _values(letter: Letter, app_base_url: str) -> LetterValues:
    return letter_values(letter.wrap, letter.edition.year, app_base_url)


def state_payload(letter: Letter, app_base_url: str) -> dict[str, Any]:
    """The mentor's state (contract ``WireWrapState``); the P.S. filled once
    goals are set. `FillError` as `letter_payload`."""
    row = letter.state
    if row is None:
        return dict.fromkeys(_STATE, None) | {"banner_dismissed": False}
    ps = None
    if row.goals is not None:
        ps = ps_line(letter.stored, _values(letter, app_base_url), GoalValues(**row.goals))
    return {
        "first_opened_at": row.first_opened_at,
        "last_scene_key": row.last_scene_key,
        "banner_dismissed": row.banner_dismissed_at is not None,
        "goals": row.goals,
        "goals_set_at": row.goals_set_at,
        "ps": ps,
        "sealed_at": row.sealed_at,
    }


_STATE = ("first_opened_at", "last_scene_key", "goals", "goals_set_at", "ps", "sealed_at")


async def letter_payload(
    session: AsyncSession, letter: Letter, app_base_url: str
) -> dict[str, Any]:
    """The whole letter (contract ``WireWrapLetter``). `FillError` when the
    live figures no longer fill a loaded line."""
    edition, wrap, flags = letter.edition, letter.wrap, letter.flags
    values = _values(letter, app_base_url)
    picked = [str(review) for review in letter.stored.get("quote_review_ids", [])]
    voices = await quotes(session, picked, published(wrap.mentor_id)) if flags["quotes"] else []
    shown = scenes(wrap.figures, wrap.doc, flags, letter.hidden)
    joined = wrap.member_since.astimezone(wrap.zone).date()
    return {
        "edition": edition_block(edition, flags),
        "mentor": {
            "first_name": values.first_name,
            "handle": wrap.handle,
            "profile_url": values.profile_link,
            "member_since": joined,
        },
        "scenes": shown,
        "carousel_pages": carousel_pages(shown, wrap.figures),
        "figures": wrap.figures,
        "content": letter_content(letter.stored, values, voices) | doc_content(wrap.doc),
        "tier": wrap.doc.tier,
        "rules": wrap.doc.rules,
        "reviews": wrap.figures.reviews,
        "state": state_payload(letter, app_base_url),
    }


def doc_content(doc: WrapDoc) -> dict[str, Any]:
    """The computed archetype and stamps, as the letter's ``content`` carries
    them: the designer's words (`domain.wrap_badges`), slot 1 joining, 2
    activity, 3 day."""
    archetype = doc.archetype
    return {
        "archetype": None
        if archetype is None
        else {
            "key": archetype.key,
            "name": archetype.name,
            "line": archetype.line,
            "icon": archetype.icon,
        },
        "stamps": [
            {
                "slot": slot,
                "key": badge.key,
                "category": badge.category,
                "name": badge.name,
                "sub": badge.sub,
                "caption_1": badge.line,
                "caption_2": None,
                "icon": badge.icon,
            }
            for slot, badge in enumerate(doc.stamps, start=1)
        ],
    }


async def current_editions(
    session: AsyncSession,
    user: UUID,
    app_base_url: str | None,
    *,
    kinds: frozenset[WrapKind],
    in_preview: bool,
    now: dt.datetime,
) -> list[dict[str, Any]]:
    """Every edition of ``kinds`` this request sees, the newest first, with
    what Home needs from the caller's own letter (contract
    ``WireWrapEditionSummary``). Each kind has its own switch, so the caller
    passes the kinds switched on and the caller may see."""
    if not kinds:
        return []
    statuses = SHOWN | ({WrapStatus.PREVIEW} if in_preview else set())
    editions = await session.scalars(
        select(WrapEdition)
        .where(WrapEdition.status.in_(statuses), WrapEdition.kind.in_(kinds))
        .order_by(WrapEdition.year.desc(), WrapEdition.kind)
    )
    found = []
    for edition in editions.all():
        flags = seen(edition, in_preview=in_preview)
        if flags is None or (edition.kind is WrapKind.PLATFORM and not flags["platform_wrap"]):
            # A platform edition switched off in the app is never a link to a 404.
            continue
        letter = None
        if edition.kind is WrapKind.MENTOR_LETTER and app_base_url is not None:
            letter = await _letter(session, edition, flags, user, now)
        banner = None
        if letter is not None and app_base_url is not None:
            try:
                content = letter_content(letter.stored, _values(letter, app_base_url), [])
            except FillError as exc:
                cannot_fill(edition.key, user, exc)
                letter = None
            else:
                if flags["entry_banner"]:
                    archetype = letter.wrap.doc.archetype
                    banner = {
                        "first_name": letter.wrap.first_name,
                        "archetype_icon": None if archetype is None else archetype.icon,
                        "archetype_key": None if archetype is None else archetype.key,
                        "body": content["banner_body"],
                    }
        state = None if letter is None else letter.state
        found.append(
            {
                "key": edition.key,
                "kind": edition.kind,
                "year": edition.year,
                "design_version": edition.design_version,
                "entry_banner": flags["entry_banner"],
                "platform_wrap": flags["platform_wrap"],
                "platform_public_link": flags["platform_public_link"],
                "has_letter": letter is not None,
                "sealed": state is not None and state.sealed_at is not None,
                "sealed_at": None if state is None else state.sealed_at,
                "banner_dismissed": state is not None and state.banner_dismissed_at is not None,
                "banner": banner,
            }
        )
    return found


def cannot_fill(key: str, mentor: UUID, exc: FillError) -> None:
    """A loaded letter the live figures no longer fill: the mentor is shown
    no letter, and the team is told which one to fix (ids only)."""
    logger.error(
        "wrap letter cannot fill",
        extra={"edition": key, "mentor_id": str(mentor), "reason": str(exc)},
    )


def _upsert(letter: Letter, **values: Any) -> Insert:
    return insert(MentorWrapState).values(
        edition_id=letter.edition.id, mentor_id=letter.wrap.mentor_id, **values
    )


_KEY = [MentorWrapState.mentor_id, MentorWrapState.edition_id]


async def patch_state(
    session: AsyncSession,
    letter: Letter,
    *,
    last_scene_key: str | None,
    quiz: tuple[str, int | str] | None,
    banner_dismissed: bool,
    now: dt.datetime,
) -> MentorWrapState:
    """Record what the mentor did. Reaching a scene or answering a quiz opens
    the letter, so the first such call sets ``first_opened_at``; dismissing the
    Home banner does not. Every time is kept from its first setting."""
    opened = now if last_scene_key is not None or quiz is not None else None
    answers = {} if quiz is None else {quiz[0]: quiz[1]}
    base = _upsert(
        letter,
        first_opened_at=opened,
        last_scene_key=last_scene_key,
        quiz_answers=answers,
        banner_dismissed_at=now if banner_dismissed else None,
    )
    new = base.excluded
    query = base.on_conflict_do_update(
        index_elements=_KEY,
        set_={
            "first_opened_at": func.coalesce(MentorWrapState.first_opened_at, new.first_opened_at),
            "last_scene_key": func.coalesce(new.last_scene_key, MentorWrapState.last_scene_key),
            "quiz_answers": MentorWrapState.quiz_answers.op("||")(new.quiz_answers),
            "banner_dismissed_at": func.coalesce(
                MentorWrapState.banner_dismissed_at, new.banner_dismissed_at
            ),
        },
    ).returning(MentorWrapState)
    row: MentorWrapState = (
        await session.scalars(query, execution_options={"populate_existing": True})
    ).one()
    return row


async def set_goals(
    session: AsyncSession, letter: Letter, goals: GoalValues, *, now: dt.datetime
) -> MentorWrapState | None:
    """Set next year's goals and queue ``wrap_goals_set``; ``None``, changing
    nothing, once the letter is sealed."""
    value = {"mentees": goals.mentees, "hours": goals.hours, "sessions": goals.sessions}
    base = _upsert(letter, goals=value, goals_set_at=now)
    query = base.on_conflict_do_update(
        index_elements=_KEY,
        set_={"goals": base.excluded.goals, "goals_set_at": base.excluded.goals_set_at},
        where=MentorWrapState.sealed_at.is_(None),
    ).returning(MentorWrapState)
    row: MentorWrapState | None = (
        await session.scalars(query, execution_options={"populate_existing": True})
    ).one_or_none()
    if row is not None:
        await _outcome(session, AnalyticsEvent.WRAP_GOALS_SET, letter, now)
    return row


async def seal_letter(
    session: AsyncSession, letter: Letter, *, now: dt.datetime
) -> MentorWrapState:
    """Seal the letter once: the first call sets ``sealed_at`` and queues
    ``wrap_letter_sealed``; a later one changes nothing and queues nothing."""
    base = _upsert(letter, sealed_at=now)
    query = base.on_conflict_do_update(
        index_elements=_KEY,
        set_={"sealed_at": base.excluded.sealed_at},
        where=MentorWrapState.sealed_at.is_(None),
    ).returning(MentorWrapState)
    row: MentorWrapState | None = (
        await session.scalars(query, execution_options={"populate_existing": True})
    ).one_or_none()
    if row is not None:
        await _outcome(session, AnalyticsEvent.WRAP_LETTER_SEALED, letter, now)
        return row
    # Sealed before: read it afresh, not the row this request loaded first.
    sealed: MentorWrapState = (
        await session.scalars(
            select(MentorWrapState).where(
                MentorWrapState.edition_id == letter.edition.id,
                MentorWrapState.mentor_id == letter.wrap.mentor_id,
            ),
            execution_options={"populate_existing": True},
        )
    ).one()
    return sealed


async def _outcome(
    session: AsyncSession, event: AnalyticsEvent, letter: Letter, now: dt.datetime
) -> None:
    await enqueue_analytics(
        session, event, letter.wrap.mentor_id, {"edition": letter.edition.key}, at=now
    )
