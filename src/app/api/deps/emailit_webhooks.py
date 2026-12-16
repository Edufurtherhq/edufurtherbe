"""Emailit's webhook: one unsubscribe stops all marketing (decision 381).

**Verified before anything is read**, against the raw body. Each unsubscribe
turns that person's Emailit marketing status off; nothing turns it back on
(`domain.marketing_consent`). **No queue of our own**: turning it off twice is
the same as once, so a failure that may pass answers 502 and Emailit's own
retries (eleven over about three days, same event ids) are the queue.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps.core import _configured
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

__all__ = ["EmailitCallbackDep", "emailit_callback"]

logger = logging.getLogger(__name__)


async def emailit_callback(request: Request) -> int:
    """Verify the delivery, then turn marketing off for each unsubscribe.
    Returns how many people's marketing was turned off."""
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
    stopped = 0
    for email in read.unsubscribed:
        stopped += await asyncio.to_thread(provider.stop_marketing, email)
    logger.info(
        "emailit unsubscribes applied",
        extra={
            "unsubscribed": len(read.unsubscribed),
            "stopped": stopped,
            "resubscribed_left_alone": read.resubscribed,
        },
    )
    if read.unreadable:
        # Counts only, never an address: the payload is not what we expect.
        logger.warning("emailit unsubscribes unreadable", extra={"unreadable": read.unreadable})
    return stopped


EmailitCallbackDep = Annotated[int, Depends(emailit_callback)]
