"""Emailit's webhook: one unsubscribe stops all marketing (decision 381), and
a resubscribe the person made turns it back on (decision 382).

**Verified before anything is read**, against the raw body. Only the latest
choice for an address is applied (`infra.db.marketing_choices`). **No queue of
our own**: a failure that may pass answers 502, its choice is not recorded, and
Emailit's own retries (eleven over about three days, same event ids) are the
queue.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import time
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps.core import SessionDep, _configured
from app.api.deps.thank_you_videos import audiences
from app.core.errors import AuthenticationError
from app.domain.marketing_consent import read_marketing_events
from app.infra.clients.emailit_audiences import AudiencesPort
from app.infra.clients.emailit_webhooks import (
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    verify_emailit_signature,
)
from app.infra.clients.scheduler import UntrustedCallbackError
from app.infra.db.marketing_choices import apply_choices

__all__ = ["EmailitCallbackDep", "emailit_callback"]

logger = logging.getLogger(__name__)


async def emailit_callback(request: Request, session: SessionDep) -> int:
    """Verify the delivery, then apply each choice that is the latest for its
    address. Returns how many people's marketing was turned off or on."""
    secret = _configured(request).emailit_webhook_secret
    body = await request.body()
    try:
        verify_emailit_signature(
            secret=secret.get_secret_value() if secret is not None else "",
            timestamp=request.headers.get(TIMESTAMP_HEADER, ""),
            signature=request.headers.get(SIGNATURE_HEADER, ""),
            body=body,
            now=time.time(),
        )
    except UntrustedCallbackError as exc:
        raise AuthenticationError(str(exc)) from exc
    try:
        events = json.loads(body)
    except ValueError:
        events = None  # verified but unreadable: nothing to act on, never retried
    read = read_marketing_events(events)
    provider: AudiencesPort = audiences(request)
    applied = await apply_choices(session, provider, read.choices, now=dt.datetime.now(dt.UTC))
    # Counts only, never an address.
    logger.info(
        "emailit marketing choices applied",
        extra={
            "choices": len(read.choices),
            "stopped": applied.stopped,
            "resumed": applied.resumed,
            "outdated": applied.outdated,
            "untimed_resubscribes": applied.untimed,
        },
    )
    if read.unreadable:
        logger.warning(
            "emailit marketing choices unreadable", extra={"unreadable": read.unreadable}
        )
    return applied.stopped + applied.resumed


EmailitCallbackDep = Annotated[int, Depends(emailit_callback)]
