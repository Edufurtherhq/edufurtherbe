"""An admin reminds mentees to record their thank-you (decision 372).

**The reminder is Emailit's, started by a tag** (`domain.thank_you_reminders`):
the invite's link exists only as its digest here and as a field on the
mentee's Emailit contact, so the tag is removed and added again, which starts
the reminder automation that reads that field. Nothing here stores, builds or
logs the link.

**Claimed, then sent, one invite at a time.** Each invite is locked, checked
against the 24-hour rule, stamped and committed (`claim_reminder`) before
Emailit is called for it off the event loop, so two admins send one reminder
and a request cancelled part-way leaves at most the one invite in flight
claimed. A mentee who opted out, has no contact in the campaign's audience, or
whose call failed before the final tag gets the earlier stamp back, so an
admin may try again; a failed final tag call may have started the reminder,
so its claim stays (`send_unknown`). Without Emailit or the campaign's
audience configured the whole request is a `503`, before anything is claimed.
Each send is logged with the invite and the admin; never an address.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request

from app.api.deps.admin_thank_you_videos import ThankYouReviewerDep
from app.api.deps.core import SessionDep, _configured
from app.api.deps.thank_you_videos import audiences
from app.api.schemas.thank_you_videos import (
    ThankYouRemindRead,
    ThankYouRemindSkip,
    ThankYouRemindWrite,
)
from app.core.errors import RemindersUnavailableError
from app.domain.thank_you_reminders import RemindSkip, remind_tag
from app.infra.clients.emailit_audiences import (
    AudienceOutcome,
    AudiencesPort,
    TriggerUnknownError,
)
from app.infra.db.thank_you_video_store import Claimed, claim_reminder, unstamp

logger = logging.getLogger(__name__)

#: What a retag that started nothing answers, as the skip it is reported as.
_NOT_SENT = {
    AudienceOutcome.SKIPPED_UNSUBSCRIBED: RemindSkip.OPTED_OUT,
    AudienceOutcome.NO_CONTACT: RemindSkip.NO_CONTACT,
    # Outside production, an unlisted mentee has no contact this environment
    # may reach (decision 378).
    AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION: RemindSkip.NO_CONTACT,
}


async def _send(
    port: AudiencesPort, claimed: Claimed, audience_id: str, admin_id: UUID
) -> RemindSkip | None:
    """Start the reminder automation for one mentee; ``None`` once it is started."""
    try:
        outcome = await asyncio.to_thread(
            port.retag, claimed.mentee_email, remind_tag(claimed.campaign), audience_id
        )
    except Exception as exc:
        unknown = isinstance(exc, TriggerUnknownError)
        logger.warning(
            "thank-you reminder not sent",
            extra={
                "invite_id": str(claimed.id),
                "admin_id": str(admin_id),
                "error": type(exc).__name__,
                "unknown": unknown,
            },
        )
        return RemindSkip.SEND_UNKNOWN if unknown else RemindSkip.SEND_FAILED
    if outcome is AudienceOutcome.ADDED:
        return None
    return _NOT_SENT.get(outcome, RemindSkip.SEND_FAILED)


async def reminded_thank_you_videos(
    body: ThankYouRemindWrite, admin_id: ThankYouReviewerDep, request: Request, session: SessionDep
) -> ThankYouRemindRead:
    """Remind each named invite's mentee, or say why not (module docstring)."""
    port = audiences(request)
    audience_id = _configured(request).thank_you_audience_id
    if not port.configured or not audience_id:
        raise RemindersUnavailableError("reminders are not set up here")
    ids = list(dict.fromkeys(body.invite_ids))
    sent: list[UUID] = []
    reasons: dict[UUID, RemindSkip] = {}
    for invite_id in ids:
        claimed = await claim_reminder(session, invite_id)
        await session.commit()
        if isinstance(claimed, RemindSkip):
            reasons[invite_id] = claimed
            continue
        failed = await _send(port, claimed, audience_id, admin_id)
        if failed is None:
            sent.append(invite_id)
            continue
        reasons[invite_id] = failed
        if failed is not RemindSkip.SEND_UNKNOWN:
            await unstamp(session, invite_id, stamped=claimed.stamped, previous=claimed.previous)
            await session.commit()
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
