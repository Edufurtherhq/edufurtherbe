"""The thank-you video invite page's two calls (decision 372).

**Unauthenticated: the link's token is the credential.** A mentee opens the
link from an email without signing in, so the token in the path is all that
names the invite. It is stored only as its digest, masked in every log line
(`infra.observability`), and never echoed.

**Every link that opens nothing is one `404` with one body**: unknown,
malformed, expired, withdrawn, or an account closed. So a guessed or stale
token says nothing about which invites exist.
"""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.api.deps.core import private_no_store
from app.api.deps.thank_you_videos import OpenInviteDep, StartedUploadDep
from app.api.errors import rate_limited
from app.api.schemas.thank_you_videos import ThankYouInviteRead, ThankYouUploadRead
from app.domain.thank_you_videos import (
    MAX_CLIP_SECONDS,
    UPLOAD_WINDOW_SECONDS,
    UPLOADS_PER_INVITE,
    send_by,
)

router = APIRouter(prefix="/api/v1/thank-you-videos", tags=["thank-you-videos"])

_NOT_FOUND = {
    "description": (
        "The link opens nothing: unknown, malformed, expired, withdrawn, or an "
        "account closed. **One body for all**, so show the same expired-link page."
    )
}


@router.get(
    "/invites/{token}",
    response_model=ThankYouInviteRead,
    summary="Read a thank-you video invite",
    description=(
        "For the invite page, before sign-in: no bearer token, the link's token "
        "is the credential. Returns both first names, the mentor's profile handle, "
        "the invite's status, the longest clip to record, the last day to send "
        "it, and why the last upload was refused (`upload_refusal`), if it was.\n\n"
        "`Cache-Control: private, no-store`: the answer changes once a clip is in."
    ),
    responses={status.HTTP_404_NOT_FOUND: _NOT_FOUND},
)
async def read_invite(invite: OpenInviteDep, response: Response) -> ThankYouInviteRead:
    private_no_store(response)
    return ThankYouInviteRead(
        mentee_first_name=invite.mentee_first_name,
        mentor_first_name=invite.mentor_first_name,
        mentor_slug=invite.mentor_slug,
        status=invite.status,
        max_seconds=MAX_CLIP_SECONDS,
        send_by=send_by(invite.expires_at),
        upload_refusal=invite.upload_refusal,
    )


@router.post(
    "/invites/{token}/upload",
    response_model=ThankYouUploadRead,
    summary="Consent and get a one-time upload URL",
    description=(
        "Records the mentee's consent (`consent` must be `true`; the first "
        "consent's time and wording version are kept on a retry) and returns a "
        "one-time URL the browser `PUT`s the clip to. Only while the invite is "
        "`invited`; asking again replaces an upload that never finished.\n\n"
        f"At most {UPLOADS_PER_INVITE} per invite in {UPLOAD_WINDOW_SECONDS / 60:g} minutes, "
        "then `429` with "
        "`Retry-After`. The clip is received once the host has processed it; poll "
        "the read until `status` is `uploaded`, or `upload_refusal` is set (the "
        "clip was refused and deleted: record again)."
    ),
    responses={
        status.HTTP_404_NOT_FOUND: _NOT_FOUND,
        status.HTTP_409_CONFLICT: {
            "description": (
                "`/problems/video-already-received`: the clip is already received "
                "or reviewed, so no new upload."
            )
        },
        **rate_limited(
            f"more than {UPLOADS_PER_INVITE} uploads for this invite in "
            f"{UPLOAD_WINDOW_SECONDS / 60:g} minutes."
        ),
        status.HTTP_502_BAD_GATEWAY: {"description": "The video host refused or was unreachable."},
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": "`/problems/video-upload-unavailable`: uploads are not set up here."
        },
    },
)
async def start_invite_upload(
    upload_url: StartedUploadDep, response: Response
) -> ThankYouUploadRead:
    private_no_store(response)
    return ThankYouUploadRead(upload_url=upload_url)
