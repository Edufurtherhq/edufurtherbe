"""Marketing's review of mentees' thank-you clips (decision 372): the list,
watching one, approving or rejecting it, and withdrawing it on request."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status

from app.api.deps.admin_thank_you_reminders import RemindedThankYouVideosDep
from app.api.deps.admin_thank_you_videos import (
    AdminThankYouPlaybackDep,
    AdminThankYouVideoDep,
    AdminThankYouVideosDep,
    ApprovedThankYouVideoDep,
    RejectedThankYouVideoDep,
    WithdrawnThankYouVideoDep,
)
from app.api.deps.core import PRIVATE_NO_STORE
from app.api.routes.admin import ADMIN_RESPONSES
from app.api.schemas.common import MAX_PAGE_SIZE, Page
from app.api.schemas.thank_you_videos import (
    AdminThankYouPlaybackRead,
    AdminThankYouVideoRead,
    ThankYouRemindRead,
)
from app.domain.thank_you_reminders import MAX_REMIND_BATCH
from app.domain.thank_you_videos import (
    ADMIN_PLAYBACK_LIFETIME,
    DEFAULT_CAMPAIGN,
    REVIEW_REASON_MAX_LENGTH,
)

router = APIRouter(prefix="/api/v1/admin/thank-you-videos", tags=["admin"])

_GATE = (
    "Every live admin grant may use this (marketing staff included). Never cached "
    "(`private, no-store`)."
)
_NOT_REVIEWABLE: dict[int | str, dict[str, Any]] = {
    status.HTTP_409_CONFLICT: {
        "description": (
            "`/problems/video-not-reviewable`: the invite is `invited` (no clip yet) "
            "or `withdrawn`, so there is nothing to review. Nothing was written."
        )
    },
    status.HTTP_422_UNPROCESSABLE_CONTENT: {
        "description": f"`reason` is over {REVIEW_REASON_MAX_LENGTH} characters."
    },
}
_REVIEW = (
    "Optional body `{reason}`. Only while the clip is `uploaded`, `approved` or "
    "`rejected`: a verdict may be changed. Records the calling admin as "
    "`reviewed_by` and the time as `reviewed_at`, and replaces the reason (null "
    "when none is sent), so it always explains the current verdict. Checked in "
    "the write itself, so a review racing a withdrawal writes nothing. "
)


@router.get(
    "",
    response_model=Page[AdminThankYouVideoRead],
    summary="List a campaign's thank-you video invites",
    description=(
        f"`campaign` defaults to `{DEFAULT_CAMPAIGN}`; `status` narrows to one status. "
        f"Oldest invite first, `limit` (default 10, at most {MAX_PAGE_SIZE}) a page. "
        "Never carries the link's token or a host id; `has_clip` says whether there "
        "is a clip to watch. " + _GATE
    ),
    responses={
        **ADMIN_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "`cursor` is not one this endpoint issued, or a parameter is invalid."
        },
    },
)
async def list_thank_you_videos(
    page: AdminThankYouVideosDep, response: Response
) -> Page[AdminThankYouVideoRead]:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return page


@router.get(
    "/{invite_id}",
    response_model=AdminThankYouVideoRead,
    summary="Read one thank-you video invite",
    description=(
        "The invite as it appears in the list, for a review opened from a link. "
        "`404` if there is none, or its mentee or mentor has deleted their account. " + _GATE
    ),
    responses=ADMIN_RESPONSES,
)
async def read_thank_you_video(
    invite: AdminThankYouVideoDep, response: Response
) -> AdminThankYouVideoRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return invite


@router.get(
    "/{invite_id}/playback",
    response_model=AdminThankYouPlaybackRead,
    summary="Watch a thank-you clip",
    description=(
        "A signed playback token for the invite's clip, good for "
        f"{ADMIN_PLAYBACK_LIFETIME.total_seconds() / 60:g} minutes; ask again after "
        "`expires_at`. Only while the clip is `uploaded`, `approved` or `rejected`; "
        "else `404`. " + _GATE
    ),
    responses={
        **ADMIN_RESPONSES,
        status.HTTP_502_BAD_GATEWAY: {"description": "The video host is not set up here."},
    },
)
async def watch_thank_you_video(
    playback: AdminThankYouPlaybackDep, response: Response
) -> AdminThankYouPlaybackRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return playback


@router.post(
    "/{invite_id}/approve",
    response_model=AdminThankYouVideoRead,
    summary="Approve a thank-you clip",
    description="Only an approved clip ever reaches the mentor. " + _REVIEW + _GATE,
    responses={**ADMIN_RESPONSES, **_NOT_REVIEWABLE},
)
async def approve_thank_you_video(
    invite: ApprovedThankYouVideoDep, response: Response
) -> AdminThankYouVideoRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return invite


@router.post(
    "/{invite_id}/reject",
    response_model=AdminThankYouVideoRead,
    summary="Reject a thank-you clip",
    description="A rejected clip stays at the host until withdrawn. " + _REVIEW + _GATE,
    responses={**ADMIN_RESPONSES, **_NOT_REVIEWABLE},
)
async def reject_thank_you_video(
    invite: RejectedThankYouVideoDep, response: Response
) -> AdminThankYouVideoRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return invite


@router.post(
    "/{invite_id}/withdraw",
    response_model=AdminThankYouVideoRead,
    summary="Withdraw a thank-you clip on request",
    description=(
        "For a removal request: deletes the clip at the video host **first**, then "
        "marks the invite `withdrawn` and forgets the clip, so the link opens nothing "
        "and no clip uploaded later is kept. From any status; the consent and any "
        "review stay as the record. Already withdrawn: answered as it stands, "
        "calling nobody. " + _GATE
    ),
    responses={
        **ADMIN_RESPONSES,
        status.HTTP_502_BAD_GATEWAY: {
            "description": "The host did not delete the clip; nothing changed. Retry."
        },
    },
)
async def withdraw_thank_you_video(
    invite: WithdrawnThankYouVideoDep, response: Response
) -> AdminThankYouVideoRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return invite


@router.post(
    "/remind",
    response_model=ThankYouRemindRead,
    summary="Remind mentees to record their thank-you",
    description=(
        f"Body `{{invite_ids}}`: 1 to {MAX_REMIND_BATCH} invite ids. Each mentee whose "
        "invite is `invited` and still open, with no reminder (by an admin, or the "
        "campaign's automatic ones) sent in the last 24 hours or due in the next "
        "24, is sent the reminder email with their own link, through the email "
        "provider. Every other id is answered in `skipped` with a reason: "
        "`not_found`, `not_invited`, `expired`, `reminded_recently`, `opted_out`, "
        "`no_contact`, `send_failed` (nothing sent; may be retried) or "
        "`send_unknown` (may have been sent; not retried for 24 hours). One id "
        "failing never fails the rest; the ids are reminded one at a time. Two "
        "admins reminding at once send one reminder. " + _GATE
    ),
    responses={
        **ADMIN_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": f"No ids, more than {MAX_REMIND_BATCH}, or an unknown key."
        },
        status.HTTP_503_SERVICE_UNAVAILABLE: {
            "description": (
                "`/problems/reminders-unavailable`: the email provider or the "
                "campaign's audience is not set up here. Nothing was sent or recorded."
            )
        },
    },
)
async def remind_thank_you_videos(
    reminded: RemindedThankYouVideosDep, response: Response
) -> ThankYouRemindRead:
    response.headers["Cache-Control"] = PRIVATE_NO_STORE
    return reminded
