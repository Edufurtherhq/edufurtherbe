"""A mentor's thank-you reveal (decision 373).

**Another router on `/api/v1/me`**, as `me_notices` records: the prefix is
shared, the subject is not. Switched off or not ready, every request is the
one `404` before the token is read (`require_reveal_ready`).
"""

from fastapi import APIRouter, Depends, Response, status

from app.api.deps.core import PRIVATE_NO_STORE
from app.api.deps.thank_you_reveal import OwnThankYouDep, require_reveal_ready
from app.api.schemas.me_thank_you import ThankYouRevealRead

router = APIRouter(
    prefix="/api/v1/me", tags=["thank-you-videos"], dependencies=[Depends(require_reveal_ready)]
)


@router.get(
    "/thank-you",
    response_model=ThankYouRevealRead,
    summary="Your thank-you videos",
    description=(
        "For a mentor who has completed at least one session: the team's "
        "thank-you video, or `null` when the team has none, and the clips "
        "their mentees recorded for them that the team approved, the first "
        "approved first. Each video comes with a token that plays it for two "
        "hours.\n\n"
        "Open the player by itself while `seen` is false; when it is closed, "
        "`PUT /me/seen-items/{notice_key}`. It stays replayable from here.\n\n"
        "`404` to everybody while the reveal is switched off or not ready, to "
        "a caller who has never completed a session as a mentor, and when "
        "there is neither a team video nor a clip: show nothing. "
        "`Cache-Control: private, no-store`."
    ),
    responses={
        status.HTTP_401_UNAUTHORIZED: {
            "description": "The bearer token is absent, malformed, expired or wrongly signed."
        },
        status.HTTP_403_FORBIDDEN: {
            "description": "An admin previewing the mentor: the clips are the mentor's alone."
        },
        status.HTTP_404_NOT_FOUND: {
            "description": (
                "Switched off, not ready, not a mentor who completed a session, or nothing to play."
            )
        },
        status.HTTP_502_BAD_GATEWAY: {"description": "The video host could not sign a token."},
    },
)
async def read_own_thank_you(reveal: OwnThankYouDep, response: Response) -> ThankYouRevealRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return reveal
