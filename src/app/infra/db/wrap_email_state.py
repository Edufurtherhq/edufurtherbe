"""Whether a queued wrap entry email is still owed (decision 379): the Platform
wrap's invitation or its reminder, or the letter's "your letter is ready".

Apart from `wrap_emails` because the outbox's send-time check imports it,
and `wrap_emails` reaches the outbox through `wrap_platform`.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.domain.enums import WrapKind
from app.domain.notifications import Notification
from app.domain.wraps import WrapRuleError, check_entry_email, effective_flags
from app.infra.clients.notifications import template_gap
from app.infra.db.analytics_scope import sendable
from app.infra.db.marketing_choices import unsubscribed
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.user import User
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.predicates import application_approved
from app.infra.db.wrap_content import letter_row

__all__ = [
    "ENTRY_EMAILS",
    "INVITE_KIND",
    "LETTER_READY_KIND",
    "REMINDER",
    "REMINDER_KIND",
    "EntryEmail",
    "check_entry_edition",
    "check_template",
    "entry_email",
    "entry_email_state",
    "invitable_mentor",
    "subscribed",
]

#: An email's outbox ``kind``: with the edition and the recipient, what makes
#: it once per mentor (`uq_outbox_events_reminder`).
INVITE_KIND = "wrap_invite"
LETTER_READY_KIND = "wrap_letter_ready"
REMINDER_KIND = "wrap_platform_reminder"


@dataclass(frozen=True, slots=True)
class EntryEmail:
    """The email an edition of one kind sends, and its outbox ``kind``."""

    notification: Notification
    kind: str


#: Each kind of edition's one entry email.
ENTRY_EMAILS: dict[WrapKind, EntryEmail] = {
    WrapKind.PLATFORM: EntryEmail(Notification.WRAP_PLATFORM_INVITE, INVITE_KIND),
    WrapKind.MENTOR_LETTER: EntryEmail(Notification.WRAP_LETTER_READY, LETTER_READY_KIND),
}
#: The Platform wrap's reminder (owner, 2026-12-20): the invitation's rules,
#: so every approved mentor not unsubscribed, under its own ``kind``.
REMINDER = EntryEmail(Notification.WRAP_PLATFORM_REMINDER, REMINDER_KIND)


def entry_email(kind: WrapKind, *, reminder: bool) -> EntryEmail:
    """The email an edition of ``kind`` sends: its entry email, or with
    ``reminder`` the Platform wrap's reminder; a letter edition has none."""
    if not reminder:
        return ENTRY_EMAILS[kind]
    if kind is not WrapKind.PLATFORM:
        raise WrapRuleError("only a platform edition sends a reminder")
    return REMINDER


def invitable_mentor() -> list[Any]:
    """An approved mentor on a live profile, joined to their `User`, whom an
    email may be about (`sendable`: not deleted, not internal)."""
    return [*application_approved(), sendable(User)]


def check_entry_edition(edition: WrapEdition, settings: Settings, *, allow_preview: bool) -> None:
    """`check_entry_email` for ``edition`` as ``settings`` configure it: each
    kind waits for its own setting."""
    platform = edition.kind is WrapKind.PLATFORM
    check_entry_email(
        edition.kind,
        edition.status,
        effective_flags(edition.flags),
        switched_on=settings.platform_wrap_enabled if platform else settings.mentor_wrap_enabled,
        allow_preview=allow_preview,
        production=settings.environment == "production",
    )


def check_template(settings: Settings, email: EntryEmail) -> None:
    """Refuse to queue ``email`` before ``EMAIL_TEMPLATES`` maps its
    template: a row re-checked at send time waits uncounted for one, and a
    batch of them would fill every hourly sweep's batch meanwhile."""
    if gap := template_gap(settings, email.notification):
        raise WrapRuleError(gap)


async def subscribed(session: AsyncSession, mentors: list[UUID]) -> list[UUID]:
    """``mentors`` less those whose latest Emailit choice is an unsubscribe
    (decision 381), in order: a wrap email is marketing, so it never reaches
    them, whether they unsubscribed before it was queued or after."""
    if not mentors:
        return []
    found = await session.execute(select(User.id, User.email).where(User.id.in_(mentors)))
    emails: dict[UUID, str] = dict(found.tuples().all())
    out = await unsubscribed(session, emails.values())
    return [mentor for mentor in mentors if mentor in emails and emails[mentor] not in out]


async def entry_email_state(
    session: AsyncSession, edition_id: UUID, payload: dict[str, Any], now: dt.datetime
) -> Literal["due", "wait", "stale"]:
    """`due` while the edition still sends and the mentor is still owed it:
    not unsubscribed (`subscribed`), and for an invitation or reminder still
    approved and reachable; for a letter, still a letter mentor (live, not
    internal), not excluded, whose letter shows.
    `wait` while a letter's words are missing or no longer fill (or there is
    no ``APP_BASE_URL`` to check them by): the team fixes the file, and the
    row goes once it shows, where `stale` would block it for good. Else
    `stale`, skipped for good."""
    edition = await session.get(WrapEdition, edition_id)
    if edition is None:
        return "stale"
    settings = get_settings()
    try:
        check_entry_edition(edition, settings, allow_preview=payload.get("allow_preview") is True)
    except WrapRuleError:
        return "stale"
    mentor = UUID(str(payload["recipient_id"]))
    if not await subscribed(session, [mentor]):
        return "stale"
    if edition.kind is WrapKind.MENTOR_LETTER:
        row = await letter_row(
            session, edition, mentor, now=now, app_base_url=settings.app_base_url
        )
        if row is None or row.excluded:
            return "stale"
        return "due" if row.shows else "wait"
    approved = await session.scalar(
        select(MentorProfile.user_id)
        .join(User, User.id == MentorProfile.user_id)
        .where(MentorProfile.user_id == mentor, *invitable_mentor())
    )
    return "due" if approved is not None else "stale"
