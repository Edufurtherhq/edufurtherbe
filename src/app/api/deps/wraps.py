"""A mentor's year-end wrap letter, `/api/v1/wraps` (decision 379).

`CurrentUserDep` is the only identity: the path names an edition, never a
person, and every read and write is scoped to the caller in its query
(`infra.db.wrap_letters`). **Each wrap has its own switch.** Letters off
(`MENTOR_WRAP_ENABLED`), or with no app address to link the profile from,
`/current` lists no letter edition and every letter route is the one `404` an
unknown route gives; the Platform wrap off (`PLATFORM_WRAP_ENABLED`), the same
for platform editions and both platform routes. **No letter** (an unknown
or unseen edition, a mentor outside its audience, excluded or with no words
loaded, or words the live figures no longer fill) is one `404` too, so nothing
says which. An admin's preview of a mentor reads their letter, including an
edition still in preview, and writes nothing (the central read-only guard).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import time
from dataclasses import dataclass
from typing import Annotated, NoReturn

from fastapi import Depends, Path, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.core import (
    NO_SUCH_ENDPOINT,
    CurrentUserDep,
    SessionDep,
    _configured,
    in_preview,
)
from app.api.schemas.wrap_platform import PlatformWrapRead
from app.api.schemas.wraps import (
    WrapGoalsWrite,
    WrapLetterRead,
    WrapsCurrentRead,
    WrapStatePatch,
    WrapStateRead,
)
from app.core.errors import (
    NotFoundError,
    RateLimitedError,
    ValidationError,
    WrapLetterSealedError,
)
from app.domain.analytics import TabCache
from app.domain.enums import WrapKind
from app.domain.rate_limits import SlidingWindow, retry_after_seconds
from app.domain.wrap_content import FillError
from app.domain.wrap_letters import check_goals, quiz_answer
from app.domain.wrap_scenes import scenes
from app.domain.wraps import EDITION_KEY_PATTERN, YEARS, WrapRuleError
from app.infra.db.models.wraps import MentorWrapState
from app.infra.db.wrap_letters import (
    Letter,
    cannot_fill,
    current_editions,
    letter_for,
    letter_payload,
    patch_state,
    seal_letter,
    set_goals,
    state_payload,
)
from app.infra.db.wrap_platform import (
    in_app_edition,
    platform_payload,
    platform_viewer,
    public_edition,
)

__all__ = [
    "CurrentWrapsDep",
    "OwnLetterDep",
    "PatchedStateDep",
    "PlatformWrapDep",
    "PublicPage",
    "PublicPlatformWrapDep",
    "SealedStateDep",
    "SetGoalsDep",
]

logger = logging.getLogger(__name__)

#: The answer when a caller has no letter in an edition.
NO_LETTER = "no letter"

EditionKey = Annotated[
    str,
    Path(
        pattern=EDITION_KEY_PATTERN,
        max_length=64,
        description="The edition's key, e.g. `mentor_2026`.",
        examples=["mentor_2026"],
    ),
]


def _app_url(request: Request) -> str | None:
    """The app's address while letters are on, else ``None``: switched off."""
    settings = _configured(request)
    return settings.app_base_url if settings.mentor_wrap_enabled else None


def _platform_on(request: Request) -> bool:
    return _configured(request).platform_wrap_enabled


async def current_wraps(
    request: Request, user: CurrentUserDep, session: SessionDep
) -> WrapsCurrentRead:
    """Every edition the caller sees, of each kind switched on; the Platform
    wrap's only for its audience."""
    base = _app_url(request)
    kinds = set() if base is None else {WrapKind.MENTOR_LETTER}
    if _platform_on(request) and await platform_viewer(session, user["id"]):
        kinds.add(WrapKind.PLATFORM)
    editions = await current_editions(
        session,
        user["id"],
        base,
        kinds=frozenset(kinds),
        in_preview=in_preview(request),
        now=dt.datetime.now(dt.UTC),
    )
    return WrapsCurrentRead.model_validate({"editions": editions})


CurrentWrapsDep = Annotated[WrapsCurrentRead, Depends(current_wraps)]


@dataclass(frozen=True, slots=True)
class OwnLetter:
    """The caller's letter, and the app address its links use."""

    letter: Letter
    app_base_url: str


async def own_letter(
    key: EditionKey, request: Request, user: CurrentUserDep, session: SessionDep
) -> OwnLetter:
    """The caller's letter in ``key``, or `404`."""
    base = _app_url(request)
    if base is None:
        raise NotFoundError(NO_SUCH_ENDPOINT)
    letter = await letter_for(
        session, key, user["id"], in_preview=in_preview(request), now=dt.datetime.now(dt.UTC)
    )
    if letter is None:
        raise NotFoundError(NO_LETTER)
    return OwnLetter(letter, base)


OwnLetterDep = Annotated[OwnLetter, Depends(own_letter)]


async def read_letter(own: OwnLetterDep, session: SessionDep) -> WrapLetterRead:
    """The whole letter. Writes nothing."""
    try:
        payload = await letter_payload(session, own.letter, own.app_base_url)
    except FillError as exc:
        _no_letter(own.letter, exc)
    return WrapLetterRead.model_validate(payload)


LetterDep = Annotated[WrapLetterRead, Depends(read_letter)]


def _no_letter(letter: Letter, exc: FillError) -> NoReturn:
    cannot_fill(letter.edition.key, letter.wrap.mentor_id, exc)
    raise NotFoundError(NO_LETTER) from exc


async def _answer(session: AsyncSession, own: OwnLetter, row: MentorWrapState) -> WrapStateRead:
    """The state after a write, committed only once it renders."""
    try:
        payload = state_payload(dataclasses.replace(own.letter, state=row), own.app_base_url)
    except FillError as exc:
        await session.rollback()
        _no_letter(own.letter, exc)
    await session.commit()
    return WrapStateRead.model_validate(payload)


async def patched_state(
    body: WrapStatePatch, own: OwnLetterDep, session: SessionDep
) -> WrapStateRead:
    """Record the scene reached, a quiz answer or the banner dismissed."""
    letter = own.letter
    shown = scenes(letter.wrap.figures, letter.wrap.doc, letter.flags, letter.hidden)
    problems: list[tuple[str, str]] = []
    if body.last_scene_key is not None and body.last_scene_key not in shown:
        problems.append(("/last_scene_key", "not one of this letter's scenes"))
    quiz = None
    if body.quiz_answer is not None:
        if not letter.flags["quizzes"]:
            problems.append(("/quiz_answer", "quizzes are switched off"))
        elif body.quiz_answer.scene_key not in shown:
            problems.append(("/quiz_answer/scene_key", "not one of this letter's scenes"))
        else:
            try:
                answer = quiz_answer(body.quiz_answer.scene_key, body.quiz_answer.answer)
            except WrapRuleError as exc:
                problems.append(("/quiz_answer", str(exc)))
            else:
                quiz = (body.quiz_answer.scene_key, answer)
    if body.last_scene_key is None and body.quiz_answer is None and not body.banner_dismissed:
        problems.append(("", "send last_scene_key, quiz_answer or banner_dismissed"))
    if problems:
        raise ValidationError("the state cannot be recorded", field_errors=tuple(problems))
    row = await patch_state(
        session,
        own.letter,
        last_scene_key=body.last_scene_key,
        quiz=quiz,
        banner_dismissed=bool(body.banner_dismissed),
        now=dt.datetime.now(dt.UTC),
    )
    return await _answer(session, own, row)


PatchedStateDep = Annotated[WrapStateRead, Depends(patched_state)]


async def goals_set(body: WrapGoalsWrite, own: OwnLetterDep, session: SessionDep) -> WrapStateRead:
    """Set next year's goals: `404` with goals switched off, `422` out of
    their limits, `409` once sealed."""
    if not own.letter.flags["goals"]:
        raise NotFoundError(NO_SUCH_ENDPOINT)
    try:
        goals = check_goals(body.model_dump())
    except WrapRuleError as exc:
        raise ValidationError(str(exc)) from exc
    row = await set_goals(session, own.letter, goals, now=dt.datetime.now(dt.UTC))
    if row is None:
        raise WrapLetterSealedError("the letter is sealed")
    return await _answer(session, own, row)


SetGoalsDep = Annotated[WrapStateRead, Depends(goals_set)]


async def sealed(own: OwnLetterDep, session: SessionDep) -> WrapStateRead:
    """Seal the letter, once: `404` with sealing switched off."""
    if not own.letter.flags["seal"]:
        raise NotFoundError(NO_SUCH_ENDPOINT)
    row = await seal_letter(session, own.letter, now=dt.datetime.now(dt.UTC))
    return await _answer(session, own, row)


SealedStateDep = Annotated[WrapStateRead, Depends(sealed)]


# --------------------------------------------------------------------------
# The Platform wrap
# --------------------------------------------------------------------------

#: How long the public page is kept, here and by any cache on the way.
PUBLIC_WRAP_SECONDS = 300

#: The answer when a platform page is not there for this caller.
NO_PLATFORM_WRAP = "no platform wrap"

WrapYear = Annotated[
    int,
    Path(
        ge=YEARS.start,
        le=YEARS.stop - 1,
        description="The edition's year, e.g. `2026`.",
        examples=[2026],
    ),
]


async def platform_wrap(
    key: EditionKey, request: Request, user: CurrentUserDep, session: SessionDep
) -> PlatformWrapRead:
    """The Platform wrap ``key`` in the app, or `404`. Writes nothing."""
    if not _platform_on(request):
        raise NotFoundError(NO_SUCH_ENDPOINT)
    found = await in_app_edition(session, key, user["id"], in_preview=in_preview(request))
    if found is None:
        raise NotFoundError(NO_PLATFORM_WRAP)
    payload = await platform_payload(session, *found, public=False)
    return PlatformWrapRead.model_validate(payload)


PlatformWrapDep = Annotated[PlatformWrapRead, Depends(platform_wrap)]


def _within(budget: SlidingWindow, name: str) -> None:
    """Spend one of ``budget``, or refuse `429` with `Retry-After`; the first
    refusal of a spell is logged once."""
    now = time.monotonic()
    allowed, first_refusal = budget.take(now)
    if allowed:
        return
    if first_refusal:
        logger.warning("public platform wrap over its %s budget; refusing until it frees", name)
    raise RateLimitedError(
        "too many requests; try again shortly",
        retry_after_seconds=budget.retry_after(now),
    )


@dataclass(frozen=True, slots=True)
class PublicPage:
    """The public page, and how many more seconds a cache may keep it."""

    page: PlatformWrapRead
    max_age: int


async def public_platform_wrap(year: WrapYear, request: Request, session: SessionDep) -> PublicPage:
    """``year``'s Platform wrap for anyone, or `404`: no reviewer's name, and
    only mentors whose profile is public. Writes nothing.

    **Two budgets.** Every read spends the lookups budget before it touches
    the database (ten times the page budget); only a page not kept spends the
    page budget. The edition and its switches are read every time and are
    part of what a page is kept under, so a switch shows on the next read; a
    kept page tells caches only the time it has left, so no copy anywhere is
    older than `PUBLIC_WRAP_SECONDS`.
    """
    if not _platform_on(request):
        raise NotFoundError(NO_SUCH_ENDPOINT)
    _within(request.app.state.platform_wrap_public_lookups, "lookups")
    found = await public_edition(session, year)
    if found is None:
        raise NotFoundError(NO_PLATFORM_WRAP)
    edition, flags = found
    cache: TabCache = request.app.state.platform_wrap_public_cache
    key = ("platform_wrap", edition.id, edition.status, json.dumps(flags, sort_keys=True))
    now = dt.datetime.now(dt.UTC)
    kept = cache.get(key, now)
    if isinstance(kept, tuple):
        page, until = kept
        return PublicPage(page, retry_after_seconds((until - now).total_seconds()))
    _within(request.app.state.platform_wrap_public_budget, "page")
    page = PlatformWrapRead.model_validate(await platform_payload(session, *found, public=True))
    keep_for = dt.timedelta(seconds=PUBLIC_WRAP_SECONDS)
    cache.put(key, (page, now + keep_for), now, keep_for=keep_for)
    return PublicPage(page, PUBLIC_WRAP_SECONDS)


PublicPlatformWrapDep = Annotated[PublicPage, Depends(public_platform_wrap)]
