"""An admin reminds mentees to record their thank-you (decision 372).

**The reminder is Emailit's, started by a tag** (`domain.thank_you_reminders`):
the invite's link exists only as its digest here and as a field on the
mentee's Emailit contact, so the tag is removed and added again, which starts
the reminder automation that reads that field. Nothing here stores, builds or
logs the link.

**Claimed, then sent**: the invites are locked, checked against the 24-hour
rule and stamped in one transaction (`infra.db.thank_you_video_store`), and only
then is Emailit called, one mentee at a time, off the event loop. A mentee who
opted out, or a call that fails, gets the earlier stamp back so an admin may
try again. Without Emailit configured the whole request is a `503`, before
anything is claimed. Each send is logged with the invite and the admin; never
an address.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from app.api.deps.admin_thank_you_videos import ThankYouReviewerDep
from app.api.deps.core import SessionDep
from app.api.deps.thank_you_videos import audiences
from app.api.schemas.thank_you_videos import (
    ThankYouRemindRead,
    ThankYouRemindSkip,
    ThankYouRemindWrite,
)
from app.core.errors import RemindersUnavailableError
from app.domain.thank_you_reminders import RemindSkip, last_reminded_at, remind_skip, remind_tag
from app.infra.clients.emailit_audiences import AudienceOutcome, AudiencesPort
from app.infra.db.thank_you_video_store import (
    HeldInvite,
    lock_for_reminder,
    stamp_reminded,
    unstamp,
)

logger = logging.getLogger(__name__)


def _why_not(invite: HeldInvite | None, now: dt.datetime) -> RemindSkip | None:
    """Why this invite is not reminded now, or ``None`` to remind it."""
    if invite is None or invite.mentee_email is None:
        return RemindSkip.NOT_FOUND
    last = last_reminded_at(
        reminded_at=invite.reminded_at,
        asked_at=invite.created_at,
        consent_at=invite.consent_at,
        now=now,
    )
    return remind_skip(status=invite.status, expires_at=invite.expires_at, last=last, now=now)


async def _send(port: AudiencesPort, invite: HeldInvite, admin_id: UUID) -> RemindSkip | None:
    """Start the reminder automation for one mentee; ``None`` once it is started."""
    try:
        outcome = await asyncio.to_thread(
            port.retag, str(invite.mentee_email), remind_tag(invite.campaign)
        )
    except Exception as exc:
        logger.warning(
            "thank-you reminder not sent",
            extra={
                "invite_id": str(invite.id),
                "admin_id": str(admin_id),
                "error": type(exc).__name__,
            },
        )
        return RemindSkip.SEND_FAILED
    return None if outcome is AudienceOutcome.ADDED else RemindSkip.OPTED_OUT


async def reminded_thank_you_videos(
    body: ThankYouRemindWrite, admin_id: ThankYouReviewerDep, request: Request, session: SessionDep
) -> ThankYouRemindRead:
    """Remind each named invite's mentee, or say why not (module docstring)."""
    port = audiences(request)
    if not port.configured:
        raise RemindersUnavailableError("reminders are not set up here")
    ids = list(dict.fromkeys(body.invite_ids))
    now, held = await lock_for_reminder(session, ids)
    reasons: dict[UUID, RemindSkip] = {}
    claimed: list[HeldInvite] = []
    for invite_id in ids:
        reason = _why_not(held.get(invite_id), now)
        if reason is None:
            claimed.append(held[invite_id])
        else:
            reasons[invite_id] = reason
    await stamp_reminded(session, [invite.id for invite in claimed], now)
    await session.commit()
    for invite in claimed:
        failed = await _send(port, invite, admin_id)
        if failed is not None:
            reasons[invite.id] = failed
            await unstamp(session, invite.id, stamped=now, previous=invite.reminded_at)
            await session.commit()
    sent = [invite.id for invite in claimed if invite.id not in reasons]
    logger.info(
        "thank-you reminders sent",
        extra={
            "admin_id": str(admin_id),
            "sent": [str(invite_id) for invite_id in sent],
            "skipped": {str(key): str(value) for key, value in reasons.items()},
        },
    )
    return ThankYouRemindRead(
        sent=sent,
        skipped=[
            ThankYouRemindSkip(id=invite_id, reason=reasons[invite_id])
            for invite_id in ids
            if invite_id in reasons
        ],
    )


RemindedThankYouVideosDep = Annotated[ThankYouRemindRead, Depends(reminded_thank_you_videos)]
