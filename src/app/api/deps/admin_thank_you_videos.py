"""Marketing's review of thank-you clips (decision 372).

Every live admin grant may review (`THANK_YOU_REVIEW`), so marketing staff may
whichever grant they hold; without one, every route is `404`.

**Each write is scoped in its statement** (`thank_you_video_store`): a verdict
only while the clip is reviewable, a withdrawal under the invite's lock. The
admin's id is recorded on the verdict (`reviewed_by`) and logged with every
action; a reason is never logged, since it may name people.

**A withdrawal deletes the clip at the host first**, holding the invite's lock
across the call so no clip is recorded between the deletion and the write. A
host failure answers `502` with the row unchanged, for the admin to retry; a
second withdrawal is answered as the first, calling nobody.

**The approved tag follows the status** (`APPROVED_TAG`, the first-five bonus
counts it): becoming approved queues it and leaving approved, by a rejection
or a withdrawal, queues its removal, in the same transaction as the write and
only for a live mentee. The mentee keeps every other tag they had.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Annotated
from uuid import UUID

from fastapi import Body, Depends, Query, Request

from app.api.deps.core import SessionDep, require_admin
from app.api.deps.thank_you_videos import video_host
from app.api.schemas.common import (
    MAX_PAGE_SIZE,
    Page,
    clamp_limit,
    decode_id_cursor,
    encode_id_cursor,
)
from app.api.schemas.thank_you_videos import (
    AdminThankYouPlaybackRead,
    AdminThankYouVideoRead,
    ThankYouReviewWrite,
)
from app.core.errors import NotFoundError, VideoNotReviewableError
from app.domain.admin_permissions import THANK_YOU_REVIEW
from app.domain.enums import ThankYouInviteStatus
from app.domain.thank_you_videos import (
    ADMIN_PLAYBACK_LIFETIME,
    APPROVED_TAG,
    DEFAULT_CAMPAIGN,
    approved_tag_removal,
)
from app.infra.clients.video_host import VideoHostPort, VideoHostUnavailableError
from app.infra.db.outbox import THANK_YOU_INVITE, enqueue_tag
from app.infra.db.thank_you_video_store import (
    admin_invite,
    list_invites,
    live_mentee,
    lock_for_withdrawal,
    playable,
    review,
    withdraw,
)

logger = logging.getLogger(__name__)

#: Reviewing thank-you clips, by the one permission set.
ThankYouReviewerDep = Annotated[UUID, Depends(require_admin(*THANK_YOU_REVIEW))]

NO_SUCH_INVITE = "no such invite"


async def _read(
    session: SessionDep, invite_id: UUID, *, deleted_too: bool = False
) -> AdminThankYouVideoRead:
    found = await admin_invite(session, invite_id, deleted_too=deleted_too)
    if found is None:
        raise NotFoundError(NO_SUCH_INVITE)
    return AdminThankYouVideoRead.from_row(found)


async def admin_thank_you_videos(
    _: ThankYouReviewerDep,
    session: SessionDep,
    campaign: Annotated[
        str, Query(min_length=1, max_length=64, description="The campaign to list.")
    ] = DEFAULT_CAMPAIGN,
    status: Annotated[
        ThankYouInviteStatus | None, Query(description="Only invites in this status.")
    ] = None,
    limit: Annotated[int | None, Query(ge=1, le=MAX_PAGE_SIZE)] = None,
    cursor: Annotated[
        str | None, Query(description="`next_cursor` from the previous page.")
    ] = None,
) -> Page[AdminThankYouVideoRead]:
    rows, has_more = await list_invites(
        session,
        campaign=campaign,
        status=status,
        after=decode_id_cursor(cursor),
        limit=clamp_limit(limit),
    )
    next_cursor = encode_id_cursor(rows[-1]["id"]) if has_more else None
    return Page(data=[AdminThankYouVideoRead.from_row(r) for r in rows], next_cursor=next_cursor)


async def admin_thank_you_playback(
    invite_id: UUID, admin_id: ThankYouReviewerDep, request: Request, session: SessionDep
) -> AdminThankYouPlaybackRead:
    """A token playing the clip for `ADMIN_PLAYBACK_LIFETIME`; `404` without
    a clip to watch."""
    playback_id = await playable(session, invite_id)
    if playback_id is None:
        raise NotFoundError("this invite has no clip to watch")
    # Whole seconds, read before the token is signed, so the answer never
    # outlasts the token.
    expires_at = dt.datetime.fromtimestamp(
        int(time.time() + ADMIN_PLAYBACK_LIFETIME.total_seconds()), dt.UTC
    )
    token = await asyncio.to_thread(
        video_host(request).playback_token, playback_id, lifetime=ADMIN_PLAYBACK_LIFETIME
    )
    logger.info(
        "thank-you clip watched", extra={"invite_id": str(invite_id), "admin_id": str(admin_id)}
    )
    return AdminThankYouPlaybackRead(playback_id=playback_id, token=token, expires_at=expires_at)


async def _follow_approval(
    session: SessionDep,
    invite_id: UUID,
    was: ThankYouInviteStatus,
    now: ThankYouInviteStatus,
) -> None:
    """Queue `APPROVED_TAG` or its removal when the status enters or leaves
    approved (module docstring). Does not commit."""
    remove = approved_tag_removal(was, now)
    if remove is None:
        return
    mentee = await live_mentee(session, invite_id)
    if mentee is None:
        return
    await enqueue_tag(
        session,
        entity_type=THANK_YOU_INVITE,
        entity_id=invite_id,
        recipient_id=mentee,
        tag=APPROVED_TAG,
        remove=remove,
    )


def _reviewing(
    verdict: ThankYouInviteStatus,
) -> Callable[..., Awaitable[AdminThankYouVideoRead]]:
    """The dependency giving ``verdict``: `404` for no invite, `409` for one
    with no clip to review."""

    async def reviewed(
        invite_id: UUID,
        admin_id: ThankYouReviewerDep,
        session: SessionDep,
        body: Annotated[ThankYouReviewWrite | None, Body()] = None,
    ) -> AdminThankYouVideoRead:
        reason = None if body is None else body.reason
        was = await review(session, invite_id, verdict=verdict, reviewer=admin_id, reason=reason)
        if was is None:
            await session.rollback()
            current = await _read(session, invite_id)
            raise VideoNotReviewableError(
                f"this invite is {current.status.value}, with no clip to review"
            )
        await _follow_approval(session, invite_id, was, verdict)
        await session.commit()
        logger.info(
            "thank-you clip reviewed",
            extra={"invite_id": str(invite_id), "admin_id": str(admin_id), "verdict": verdict},
        )
        return await _read(session, invite_id)

    return reviewed


async def _delete_clip(host: VideoHostPort, invite_id: UUID, asset_id: str) -> None:
    """Delete the clip at the host, or `502` with the row unchanged. The host's
    own message names the asset and its request, so only the log names the asset."""
    try:
        await asyncio.to_thread(host.delete_asset, asset_id)
    except VideoHostUnavailableError as exc:
        logger.error(
            "thank-you clip not withdrawn",
            extra={
                "invite_id": str(invite_id),
                "video_asset_id": asset_id,
                "error": type(exc).__name__,
            },
        )
        raise VideoHostUnavailableError("the video host did not delete the clip; retry") from exc


async def withdrawn_thank_you_video(
    invite_id: UUID, admin_id: ThankYouReviewerDep, request: Request, session: SessionDep
) -> AdminThankYouVideoRead:
    """Delete the clip at the host, then close the invite (module docstring)."""
    held = await lock_for_withdrawal(session, invite_id)
    if held is None:
        raise NotFoundError(NO_SUCH_INVITE)
    status, asset_id = held
    if status != ThankYouInviteStatus.WITHDRAWN:
        if asset_id is not None:
            await _delete_clip(video_host(request), invite_id, asset_id)
        await withdraw(session, invite_id)
        await _follow_approval(session, invite_id, status, ThankYouInviteStatus.WITHDRAWN)
        await session.commit()
        logger.info(
            "thank-you clip withdrawn",
            extra={
                "invite_id": str(invite_id),
                "admin_id": str(admin_id),
                "had_clip": asset_id is not None,
            },
        )
    return await _read(session, invite_id, deleted_too=True)


async def admin_thank_you_video(
    invite_id: UUID, _: ThankYouReviewerDep, session: SessionDep
) -> AdminThankYouVideoRead:
    """One invite as a list row, for a review opened from a link; `404` if
    there is none, or one of its people has deleted their account."""
    return await _read(session, invite_id)


AdminThankYouVideosDep = Annotated[Page[AdminThankYouVideoRead], Depends(admin_thank_you_videos)]
AdminThankYouVideoDep = Annotated[AdminThankYouVideoRead, Depends(admin_thank_you_video)]
AdminThankYouPlaybackDep = Annotated[AdminThankYouPlaybackRead, Depends(admin_thank_you_playback)]
ApprovedThankYouVideoDep = Annotated[
    AdminThankYouVideoRead, Depends(_reviewing(ThankYouInviteStatus.APPROVED))
]
RejectedThankYouVideoDep = Annotated[
    AdminThankYouVideoRead, Depends(_reviewing(ThankYouInviteStatus.REJECTED))
]
WithdrawnThankYouVideoDep = Annotated[AdminThankYouVideoRead, Depends(withdrawn_thank_you_video)]
