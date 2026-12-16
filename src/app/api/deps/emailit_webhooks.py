"""Emailit's webhook: one unsubscribe stops all marketing (decision 381).

**Verified before anything is read**, against the raw body. Each person's last
marketing choice in the delivery sets their Emailit marketing status; every
other event is acknowledged and left alone. **No queue of our own**: setting
the status twice is the same as once, so a failed call answers 502 and
Emailit's own retries (eleven over about three days, same event ids) are the
queue.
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
from app.domain.marketing_consent import marketing_choices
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
    """Verify the delivery, then apply each person's marketing choice.
    Returns how many people's status was set."""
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
    choices = marketing_choices(events)
    provider: AudiencesPort = audiences(request)
    applied = 0
    for choice in choices:
        held = await asyncio.to_thread(
            provider.set_marketing, choice.email, subscribed=choice.subscribed
        )
        applied += held
    logger.info(
        "emailit marketing choices applied",
        extra={
            "choices": len(choices),
            "applied": applied,
            "unsubscribed": sum(not c.subscribed for c in choices),
        },
    )
    return applied


EmailitCallbackDep = Annotated[int, Depends(emailit_callback)]
