"""Sending what a request queued as soon as it has answered, rather than at the
next hourly sweep (`outbox` and `session_setups` hold the drains).
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.infra.clients.emailit_audiences import AudiencesPort
from app.infra.clients.web_push import WebPushPort
from app.infra.db.outbox import drain, drain_emailit_tags, drain_push
from app.infra.db.session_setups import SetUp, drain_setups

__all__ = ["deliver"]

logger = logging.getLogger(__name__)


async def deliver(
    factory: async_sessionmaker[AsyncSession],
    *,
    notifier: Any | None,
    web_push: WebPushPort | None,
    settings: Settings,
    ids: Sequence[UUID],
    audiences: AudiencesPort | None = None,
    set_up: SetUp,
) -> None:
    """Send these rows now, in a session of their own, after the request that
    queued them has committed and responded: the emails through `notifier`,
    the pushes through `web_push`, the contact tags through `audiences`, each
    only when there is one. Then the session it confirmed is set up through
    `set_up` (decision 401): last, so a slow vendor delays no email, and in a
    session of its own, so neither step's failure stops the other.

    **Only these rows**: anything else pending is the sweep's. A row whose
    request rolled back never existed, so there is nothing to send. A failure is
    logged and left pending; the hourly sweep retries it, as it always has.
    """
    if not ids:
        return
    messages = notifier is not None or web_push is not None or audiences is not None
    try:
        if messages:
            async with factory() as session:
                now = dt.datetime.now(dt.UTC)
                if notifier is not None:
                    await drain(session, notifier=notifier, now=now, settings=settings, ids=ids)
                if web_push is not None:
                    await drain_push(session, web_push=web_push, now=now, ids=ids)
                if audiences is not None:
                    await drain_emailit_tags(session, audiences=audiences, now=now, ids=ids)
                await session.commit()
    except Exception:
        logger.exception("could not send %d queued message(s) now; the sweep will retry", len(ids))
    try:
        async with factory() as session:
            await drain_setups(session, set_up=set_up, ids=ids)
    except Exception:
        logger.exception("could not set up a session now; the sweep will retry")
