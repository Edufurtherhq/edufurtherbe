"""Whether a queued Platform wrap invitation is still owed (decision 379).

Apart from `wrap_invites` because the outbox's send-time check imports it,
and `wrap_invites` reaches the outbox through `wrap_platform`.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.domain.notifications import Notification
from app.domain.wraps import WrapRuleError, check_invite, effective_flags
from app.infra.db.analytics_scope import sendable
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.user import User
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.predicates import application_approved

__all__ = [
    "INVITE_KIND",
    "check_invite_edition",
    "check_template",
    "invitable_mentor",
    "invite_state",
]

#: An invitation's outbox ``kind``: with the edition and the recipient, what
#: makes it once per mentor (`uq_outbox_events_reminder`).
INVITE_KIND = "wrap_invite"


def invitable_mentor() -> list[Any]:
    """An approved mentor on a live profile, joined to their `User`, whom an
    email may be about (`sendable`: not deleted, not internal)."""
    return [*application_approved(), sendable(User)]


def check_invite_edition(edition: WrapEdition, settings: Settings, *, allow_preview: bool) -> None:
    """`check_invite` for ``edition`` as ``settings`` configure it."""
    check_invite(
        edition.kind,
        edition.status,
        effective_flags(edition.flags),
        switched_on=settings.platform_wrap_enabled,
        allow_preview=allow_preview,
        production=settings.environment == "production",
    )


def check_template(settings: Settings) -> None:
    """Refuse to queue invitations before ``EMAIL_TEMPLATES`` maps their
    template: a row re-checked at send time waits uncounted for one, and a
    batch of them would fill every hourly sweep's batch meanwhile."""
    if not settings.email_templates.get(Notification.WRAP_PLATFORM_INVITE):
        raise WrapRuleError("EMAIL_TEMPLATES does not map wrap_platform_invite yet")


async def invite_state(
    session: AsyncSession, edition_id: UUID, payload: dict[str, Any], now: dt.datetime
) -> Literal["due", "stale"]:
    """`due` while the edition still invites and the mentor is still approved
    and reachable; else `stale`. ``now`` is the drain's, unused: nothing here
    waits for a time."""
    del now
    edition = await session.get(WrapEdition, edition_id)
    if edition is None:
        return "stale"
    try:
        check_invite_edition(
            edition, get_settings(), allow_preview=payload.get("allow_preview") is True
        )
    except WrapRuleError:
        return "stale"
    mentor = await session.scalar(
        select(MentorProfile.user_id)
        .join(User, User.id == MentorProfile.user_id)
        .where(
            MentorProfile.user_id == UUID(str(payload["recipient_id"])),
            *invitable_mentor(),
        )
    )
    return "due" if mentor is not None else "stale"
