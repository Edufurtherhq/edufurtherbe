"""Thank-you videos: the mentee's invite link and the video host's webhook
(decision 372).

**The link is the only credential**, so every way it can fail answers one
`404` with one body: unknown, malformed, expired, withdrawn, or either person's
account closed. The token is never logged; only invite and upload ids are.

**The webhook's signature is the whole authorization**, checked against the
raw body before anything is read, as Daily's is. Each upload labels its asset
with its invite (`invite_passthrough`), so a clip is matched to its invite by
primary key and every clip no invite wants is deleted at the host. The
current upload's clip is refused, deleted and named on the invite for its page
(`clip_refusal`) when the host failed it (``errored``) or it runs too long; the
invite stays open for another upload. A ready
clip is committed before the mentee is tagged at the marketing provider, and a
failed tag or deletion answers `502` so the host redelivers: the redelivery
changes nothing and only retries what failed. The reviewers'
email (`THANK_YOU_REVIEW_EMAILS`) is queued in the transaction that records
the clip, so it is sent once.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.core import SessionDep, _configured
from app.api.schemas.thank_you_videos import ThankYouUploadWrite
from app.core.errors import (
    AuthenticationError,
    NotFoundError,
    RateLimitedError,
    UpstreamError,
    VideoAlreadyReceivedError,
    VideoUploadUnavailableError,
)
from app.domain.enums import UploadRefusal, VideoProvider
from app.domain.notifications import Notification
from app.domain.rate_limits import KeyedSlidingWindows
from app.domain.thank_you_videos import (
    RECEIVED_TAG,
    ClipAction,
    accepts_upload,
    clip_refusal,
    invite_passthrough,
    is_invite_passthrough,
    on_clip,
    passthrough_invite,
    token_digest,
    upload_origin,
)
from app.infra.clients.emailit_audiences import AudiencesPort, audiences_for
from app.infra.clients.video_host import (
    IgnoredVideoEvent,
    UntrustedCallbackError,
    VideoEvent,
    VideoEventKind,
    VideoHostPort,
    video_host_for,
)
from app.infra.db.admin_store import admins_by_email
from app.infra.db.outbox import THANK_YOU_INVITE, enqueue
from app.infra.db.thank_you_video_store import (
    OpenInvite,
    find_open_invite,
    lock_clip_state,
    note_asset,
    record_clip,
    refuse_clip,
    start_upload,
)

logger = logging.getLogger(__name__)

#: The one refusal for every link that opens nothing.
NO_SUCH_INVITE = "no such invite"


def video_host(request: Request) -> VideoHostPort:
    """The host `main.py` wired, else the one the settings choose."""
    wired: VideoHostPort | None = getattr(request.app.state, "video_host", None)
    return wired if wired is not None else video_host_for(_configured(request))


def audiences(request: Request) -> AudiencesPort:
    """The marketing provider `main.py` wired, else the one the settings choose."""
    wired: AudiencesPort | None = getattr(request.app.state, "audiences", None)
    return wired if wired is not None else audiences_for(_configured(request))


async def _opened(session: AsyncSession, token: str) -> tuple[bytes, OpenInvite]:
    """The digest and the invite ``token`` opens, or the one `404`."""
    digest = token_digest(token)
    invite = None if digest is None else await find_open_invite(session, digest)
    if digest is None or invite is None:
        raise NotFoundError(NO_SUCH_INVITE)
    return digest, invite


async def open_invite(token: str, session: SessionDep) -> OpenInvite:
    """The invite the link opens, for the page."""
    _, invite = await _opened(session, token)
    return invite


OpenInviteDep = Annotated[OpenInvite, Depends(open_invite)]


def _within_rate(request: Request, invite: OpenInvite) -> None:
    """Refuse past `UPLOADS_PER_INVITE` upload URLs in the window, per invite:
    the link is the caller, and an address behind a proxy is not one."""
    windows: KeyedSlidingWindows = request.app.state.thank_you_upload_windows
    window, now = windows.window(invite.id), time.monotonic()
    if not window.allow(now):
        raise RateLimitedError(
            "too many uploads started for this invite; try again later",
            retry_after_seconds=max(1, math.ceil(window.wait(now))),
        )


async def started_upload(
    token: str, body: ThankYouUploadWrite, request: Request, session: SessionDep
) -> str:
    """Record the consent and a new upload, and return its one-time URL.

    Only while the invite is ``invited``. The URL is made before the row is
    written, and the write is conditional on the invite still being open and
    ``invited``, so nothing is held locked across the host's call.
    """
    host = video_host(request)
    origin = _configured(request).app_base_url
    if host.video_provider is None or not origin:
        raise VideoUploadUnavailableError("video uploads are not set up here")
    digest, invite = await _opened(session, token)
    if not accepts_upload(invite.status):
        raise VideoAlreadyReceivedError("this invite's video was already received")
    _within_rate(request, invite)
    upload = await asyncio.to_thread(
        host.create_upload,
        cors_origin=upload_origin(origin),
        passthrough=invite_passthrough(invite.id),
    )
    stored = await start_upload(
        session,
        digest,
        consent_version=body.consent_version,
        video_provider=VideoProvider(host.video_provider),
        video_upload_id=upload.video_upload_id,
    )
    if not stored:
        # The invite changed since it was read: answered as it now stands.
        await session.rollback()
        _, now_open = await _opened(session, token)
        raise VideoAlreadyReceivedError(f"this invite's video was already {now_open.status.value}")
    await session.commit()
    logger.info(
        "thank-you upload started",
        extra={"invite_id": str(invite.id), "video_upload_id": upload.video_upload_id},
    )
    return upload.upload_url


StartedUploadDep = Annotated[str, Depends(started_upload)]


async def _alert_reviewers(request: Request, session: AsyncSession, invite_id: UUID) -> None:
    """Queue the staff email for a clip now in, with the clip, so it goes once:
    a redelivery finds the clip recorded and queues nothing."""
    listed = _configured(request).thank_you_review_emails
    reviewers = await admins_by_email(session, [str(email) for email in listed])
    if len(reviewers) < len(listed):
        logger.warning(
            "thank-you reviewer address without a live admin grant",
            extra={"listed": len(listed), "admins": len(reviewers)},
        )
    await enqueue(
        session,
        Notification.THANK_YOU_VIDEO_RECEIVED,
        entity_type=THANK_YOU_INVITE,
        entity_id=invite_id,
        recipient_ids=reviewers,
    )


async def _tag_received(request: Request, email: str, invite_id: str) -> None:
    """Tag the mentee, or `502` so the host redelivers and the tag is retried."""
    try:
        await asyncio.to_thread(audiences(request).add_tags, email, [RECEIVED_TAG])
    except Exception as exc:
        logger.warning(
            "thank-you video tag failed",
            extra={"invite_id": invite_id, "error": type(exc).__name__},
        )
        raise UpstreamError("the received tag was not added; redeliver") from exc


async def _delete_assets(host: VideoHostPort, asset_ids: list[str]) -> None:
    """Delete clips nobody wants, or `502` so the host redelivers and the
    redelivery deletes them again (a missing asset counts as deleted)."""
    for asset_id in asset_ids:
        try:
            await asyncio.to_thread(host.delete_asset, asset_id)
        except Exception as exc:
            logger.error(
                "thank-you video asset not deleted",
                extra={"video_asset_id": asset_id, "error": type(exc).__name__},
            )
            raise UpstreamError("an unwanted video was not deleted; redeliver") from exc


async def _on_invite_asset(
    request: Request, session: AsyncSession, host: VideoHostPort, event: VideoEvent
) -> bool:
    """Act on an asset labelled as an invite's (`ClipAction`), under that
    invite's lock; whether it is now the invite's clip.

    Committed before anything leaves: then unwanted assets are deleted, then,
    for a ready clip, the mentee is tagged. Either failing answers `502`, and
    the redelivery decides the same way, so it repeats only what failed.
    """
    asset_id = str(event.video_asset_id)
    invite_id = passthrough_invite(event.passthrough)
    state = None if invite_id is None else await lock_clip_state(session, invite_id)
    action = on_clip(
        None if state is None else state.status,
        None if state is None else state.video_upload_id,
        None if state is None else state.video_asset_id,
        event.video_upload_id,
        asset_id,
    )
    unwanted = [asset_id] if action is ClipAction.DELETE else []
    ready = event.kind is VideoEventKind.READY
    kept = action is not ClipAction.DELETE
    refusal: UploadRefusal | None = None
    if state is not None and action is ClipAction.RECORD:
        refusal = clip_refusal(
            errored=event.kind is VideoEventKind.ERRORED, duration_seconds=event.duration_seconds
        )
        if state.video_asset_id not in (None, asset_id):
            unwanted.append(state.video_asset_id)
        if event.kind is VideoEventKind.ASSET_CREATED:
            await note_asset(session, state.invite_id, asset_id)
        elif refusal is not None:
            # Failed or longer than asked for: deleted, the page told why, and
            # the mentee may record again.
            await refuse_clip(session, state.invite_id, refusal)
            unwanted.append(asset_id)
            kept = False
        else:
            await record_clip(
                session,
                state.invite_id,
                video_asset_id=asset_id,
                video_playback_id=str(event.video_playback_id),
                duration_seconds=(
                    None if event.duration_seconds is None else round(event.duration_seconds)
                ),
            )
            if state.both_live:
                # The review link opens nothing for a closed account's clip.
                await _alert_reviewers(request, session, state.invite_id)
    await session.commit()
    logger.info(
        "thank-you video event",
        extra={
            "invite_id": None if invite_id is None else str(invite_id),
            "kind": event.kind,
            "action": action,
            "kept": kept,
            "refusal": refusal,
            "video_asset_id": asset_id,
        },
    )
    await _delete_assets(host, unwanted)
    if ready and kept and state is not None and state.mentee_email is not None:
        await _tag_received(request, state.mentee_email, str(state.invite_id))
    return kept


async def video_host_callback(request: Request, session: SessionDep) -> bool:
    """Verify the caller is the video host, then act on the event (decision 372).

    Unconfigured refuses everything (`NullVideoHost`). An asset not labelled
    as an invite's (`is_invite_passthrough`) is never touched: the team's own
    videos live on the same host. Every verified delivery this does not act on
    is acknowledged, since a refusal is only redelivered.
    """
    host = video_host(request)
    body = await request.body()
    try:
        event = await asyncio.to_thread(host.verify_webhook, body, dict(request.headers))
    except UntrustedCallbackError as exc:
        raise AuthenticationError(str(exc)) from exc
    if isinstance(event, IgnoredVideoEvent):
        return False
    # Every kind is acted on: created notes, ready records, errored refuses.
    if event.video_asset_id is None or not is_invite_passthrough(event.passthrough):
        logger.info(
            "video host event not acted on",
            extra={"kind": event.kind, "video_asset_id": event.video_asset_id},
        )
        return False
    return await _on_invite_asset(request, session, host, event)


VideoHostCallbackDep = Annotated[bool, Depends(video_host_callback)]
