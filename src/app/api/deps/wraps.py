"""A mentor's year-end wrap letter, `/api/v1/wraps` (decision 379).

`CurrentUserDep` is the only identity: the path names an edition, never a
person, and every read and write is scoped to the caller in its query
(`infra.db.wrap_letters`). **Switched off** (`MENTOR_WRAP_ENABLED`), or with
no app address to link the profile from, `/current` lists nothing and every
other route is the one `404` an unknown route gives. **No letter** (an unknown
or unseen edition, a mentor outside its audience, excluded or with no words
loaded, or words the live figures no longer fill) is one `404` too, so nothing
says which. An admin's preview of a mentor reads their letter, including an
edition still in preview, and writes nothing (the central read-only guard).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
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
from app.api.schemas.wraps import (
    WrapGoalsWrite,
    WrapLetterRead,
    WrapsCurrentRead,
    WrapStatePatch,
    WrapStateRead,
)
from app.core.errors import NotFoundError, ValidationError, WrapLetterSealedError
from app.domain.wrap_content import FillError
from app.domain.wrap_letters import check_goals, quiz_answer
from app.domain.wrap_scenes import scenes
from app.domain.wraps import EDITION_KEY_PATTERN, WrapRuleError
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

__all__ = [
    "CurrentWrapsDep",
    "OwnLetterDep",
    "PatchedStateDep",
    "SealedStateDep",
    "SetGoalsDep",
]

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
    """The app's address while wraps are on, else ``None``: switched off."""
    settings = _configured(request)
    return settings.app_base_url if settings.mentor_wrap_enabled else None


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


async def current_wraps(
    request: Request, user: CurrentUserDep, session: SessionDep
) -> WrapsCurrentRead:
    """Every edition the caller sees; none while switched off."""
    base = _app_url(request)
    if base is None:
        return WrapsCurrentRead(editions=[])
    editions = await current_editions(
        session, user["id"], base, in_preview=in_preview(request), now=_now()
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
    letter = await letter_for(session, key, user["id"], in_preview=in_preview(request), now=_now())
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
    shown = scenes(letter.wrap.figures, letter.flags, letter.hidden)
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
        now=_now(),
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
    row = await set_goals(session, own.letter, goals, now=_now())
    if row is None:
        raise WrapLetterSealedError("the letter is sealed")
    return await _answer(session, own, row)


SetGoalsDep = Annotated[WrapStateRead, Depends(goals_set)]


async def sealed(own: OwnLetterDep, session: SessionDep) -> WrapStateRead:
    """Seal the letter, once: `404` with sealing switched off."""
    if not own.letter.flags["seal"]:
        raise NotFoundError(NO_SUCH_ENDPOINT)
    row = await seal_letter(session, own.letter, now=_now())
    return await _answer(session, own, row)


SealedStateDep = Annotated[WrapStateRead, Depends(sealed)]
