"""Year-end wraps: a mentor's letter and the Platform wrap (decision 379, PRD 32).

Transport only: every rule is in `api.deps.wraps`, and every read and write is
scoped to the caller there.
"""

from typing import Any

from fastapi import APIRouter, Response, status

from app.api.deps.core import PRIVATE_NO_STORE
from app.api.deps.wraps import (
    PUBLIC_WRAP_SECONDS,
    CurrentWrapsDep,
    LetterDep,
    PatchedStateDep,
    PlatformWrapDep,
    PublicPlatformWrapDep,
    SealedStateDep,
    SetGoalsDep,
)
from app.api.errors import UNAUTHORISED, retry_after_header
from app.api.schemas.wrap_platform import PlatformWrapRead
from app.api.schemas.wraps import WrapLetterRead, WrapsCurrentRead, WrapStateRead

router = APIRouter(prefix="/api/v1/wraps", tags=["wraps"])

NO_LETTER: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "Wraps are switched off, the edition is unknown or not shown, or the "
            "caller has no letter in it (outside its audience, excluded, or no "
            "words loaded): one answer for each, so none is told from another."
        )
    }
}
STATE_UNWRITTEN: dict[int | str, dict[str, Any]] = {
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": "The body breaks a rule below; `errors` names each part at fault."
    }
}
SEALED: dict[int | str, dict[str, Any]] = {
    status.HTTP_409_CONFLICT: {
        "description": (
            "`/problems/wrap-letter-sealed`: the letter is sealed, so its goals no longer change."
        )
    }
}


@router.get(
    "/current",
    response_model=WrapsCurrentRead,
    summary="Wrap editions the caller sees",
    description=(
        "Every wrap edition the caller sees, the newest first, with what Home "
        "needs: the entry-point switches, and from the caller's own letter "
        "`has_letter`, `sealed`, `banner_dismissed` and the banner's words.\n\n"
        "Letter editions are listed only while letters are switched on, and "
        "platform editions only while the Platform wrap is and to an approved "
        "mentor; a platform edition has `has_letter` false. An admin previewing a "
        "member also sees an edition still in preview. Writes nothing. "
        "`Cache-Control: private, no-store`."
    ),
    responses=UNAUTHORISED,
)
async def read_current_wraps(wraps: CurrentWrapsDep, response: Response) -> WrapsCurrentRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return wraps


@router.get(
    "/{key}/me",
    response_model=WrapLetterRead,
    summary="Your wrap letter",
    description=(
        "The caller's letter in the edition `key`: its figures, counted live "
        "over the edition's window; the team's words with every placeholder "
        "filled; the scenes to play and the carousel's pages, in order; and "
        "what the caller has done with it (`state`). Render only `scenes`.\n\n"
        "An admin's preview reads the previewed mentor's letter, an edition "
        "still in preview included. Reading never changes `state`. "
        "`Cache-Control: private, no-store`."
    ),
    responses=UNAUTHORISED | NO_LETTER,
)
async def read_own_wrap_letter(letter: LetterDep, response: Response) -> WrapLetterRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return letter


@router.patch(
    "/{key}/me/state",
    response_model=WrapStateRead,
    summary="Record progress through your letter",
    description=(
        "Any of: `last_scene_key`, one of the letter's scenes; `quiz_answer`, "
        "a quiz scene's answer (`minutes`: whole minutes; `rhythm`: an ISO "
        "weekday 1-7; `topics`: a topic's slug), kept for metrics only; and "
        '`banner_dismissed: true`, the Home banner\'s "Remind me later".\n\n'
        "Reaching a scene or answering a quiz sets `first_opened_at` the first "
        "time; dismissing the banner does not. Each time is kept from when it "
        "was first set. Answers the whole state.\n\n"
        "`422` when the body sends none of the three, a scene the letter does "
        "not have, a quiz answer that does not fit, or a quiz answer while "
        "quizzes are switched off."
    ),
    responses=UNAUTHORISED | NO_LETTER | STATE_UNWRITTEN,
)
async def patch_own_wrap_state(state: PatchedStateDep) -> WrapStateRead:
    return state


@router.put(
    "/{key}/me/goals",
    response_model=WrapStateRead,
    summary="Set your goals for next year",
    description=(
        "Next year's goals: `mentees` 1-200, `hours` 5-500 and `sessions` "
        "1-300, each a whole number. Replaces any goals set before. Answers "
        "the whole state, with `ps` filled from the goals.\n\n"
        "`404` also while goals are switched off for the edition; `422` when a "
        "goal is outside its limits."
    ),
    responses=UNAUTHORISED | NO_LETTER | STATE_UNWRITTEN | SEALED,
)
async def put_own_wrap_goals(state: SetGoalsDep) -> WrapStateRead:
    return state


@router.post(
    "/{key}/me/seal",
    response_model=WrapStateRead,
    summary="Seal your letter",
    description=(
        "Seals the letter. **Idempotent**: the first call sets `sealed_at`, a "
        "repeat answers the same state and changes nothing. Answers the whole "
        "state.\n\n`404` also while sealing is switched off for the edition."
    ),
    responses=UNAUTHORISED | NO_LETTER,
)
async def seal_own_wrap_letter(state: SealedStateDep) -> WrapStateRead:
    return state


#: The public Platform wrap: shared links, read again and again.
PUBLIC_WRAP_CACHE = f"public, max-age={PUBLIC_WRAP_SECONDS}"
NO_PLATFORM: dict[int | str, dict[str, Any]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "The Platform wrap is switched off, the edition is unknown, not a "
            "platform edition or not shown, or the caller is not in its audience: "
            "one answer for each."
        )
    }
}


@router.get(
    "/{key}/platform",
    response_model=PlatformWrapRead,
    summary="The platform's year",
    description=(
        "The Platform wrap `key`, for an approved mentor: the platform's year in "
        "figures counted live over the edition's window, the mentors who held "
        "sessions, and the team's words. `sessions` is held; `sessions_booked` "
        "every session requested. No mentee is named.\n\n"
        "`404` while its `platform_wrap` switch is off. An admin's preview also "
        "reads an edition still in preview. Writes nothing. "
        "`Cache-Control: private, no-store`."
    ),
    responses=UNAUTHORISED | NO_PLATFORM,
)
async def read_platform_wrap(wrap: PlatformWrapDep, response: Response) -> PlatformWrapRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return wrap


@router.get(
    "/public/{year}",
    response_model=PlatformWrapRead,
    summary="The platform's year, public",
    description=(
        "`year`'s Platform wrap for anyone, signed in or not: the same shape as "
        "`/{key}/platform`, with every quote's `first_name` null and only "
        "mentors whose profile is public. `404` unless the edition is live or "
        "archived with both its `platform_wrap` and `platform_public_link` on. "
        "Writes nothing. `Cache-Control: public, max-age=300`."
    ),
    responses={
        **NO_PLATFORM,
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": "Too many public reads this minute; `Retry-After` says when to retry.",
            "headers": retry_after_header("Seconds until the page may be asked for again."),
        },
    },
)
async def read_public_platform_wrap(
    wrap: PublicPlatformWrapDep, response: Response
) -> PlatformWrapRead:
    response.headers["Cache-Control"] = PUBLIC_WRAP_CACHE
    return wrap
