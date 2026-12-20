"""A wrap edition's entry email, queued for its mentors (decision 379).

**Who.** A platform edition invites every approved mentor on a live profile
(`application_approved`) whom an email may be about (`sendable`: not deleted,
not internal), letter mentors too (owner, 2026-12-20), and its reminder goes
to the same audience, whether or not the invitation went to them. A letter
edition tells each letter mentor whose letter shows (not excluded, with words
that fill: `LetterRow.shows`, as the report's ``cannot_fill`` column reads
them); the letter audience already holds only
mentors an email may be about (`wrap_figures.counted`: live, not internal).
**Nobody who unsubscribed** is emailed (`wrap_email_state.subscribed`).

**Once per mentor and email.** Each email is an outbox row carrying
``kind``, so `uq_outbox_events_reminder` (edition, kind, recipient, channel)
turns a second run into a no-op, and the reminder's own ``kind`` sends it
once beside the invitation; the hourly drain sends them, through whichever
sender ``EMAIL_TEMPLATES`` maps the email to.

**Checked again when sent** (`wrap_email_state.entry_email_state`): a row
whose edition stopped sending (`domain.wraps.check_entry_email`), or whose
mentor is no longer owed it, is skipped for good, so ``entry_email=off``
cancels the rest rather than pausing them; a letter whose words stopped
filling waits instead, and goes once the team reloads words that fill.
Nothing is queued before
``EMAIL_TEMPLATES`` maps the template (`check_template`).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import WrapKind
from app.domain.mentor_stats import Window
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.user import User
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.outbox import enqueue
from app.infra.db.wrap_content import letter_rows
from app.infra.db.wrap_email_state import EntryEmail, invitable_mentor, subscribed
from app.infra.db.wrap_platform import platform_year

__all__ = ["EDITION_ENTITY", "Recipients", "entry_email_status", "queue_emails", "recipients"]

#: The outbox's name for what a wrap email is about.
EDITION_ENTITY = "wrap_edition"


@dataclass(frozen=True, slots=True)
class Recipients:
    """Who the email would go to, what the dry run counts, and what each
    email carries."""

    recipients: list[UUID]
    already: set[UUID]
    #: Printed as they are, in order, before the queue counts.
    counts: dict[str, int]
    variables: dict[str, str]

    @property
    def new(self) -> list[UUID]:
        return [mentor for mentor in self.recipients if mentor not in self.already]


async def entry_email_status(
    session: AsyncSession, edition: WrapEdition, email: EntryEmail
) -> dict[UUID, str]:
    """The outbox status of the edition's ``email`` for each mentor it was
    queued for: ``pending``, ``sent``, ``failed`` or ``skipped``."""
    queued = await session.execute(
        select(OutboxEvent.payload["recipient_id"].astext, OutboxEvent.status).where(
            OutboxEvent.entity_id == edition.id,
            OutboxEvent.event_type == email.notification,
            OutboxEvent.payload["kind"].astext == email.kind,
        )
    )
    return {UUID(str(recipient)): status for recipient, status in queued.all()}


async def _found(
    session: AsyncSession,
    edition: WrapEdition,
    email: EntryEmail,
    owed: list[UUID],
    counts: dict[str, int],
    variables: dict[str, str],
) -> Recipients:
    """``owed`` less the unsubscribed, counted, with those already queued."""
    kept = await subscribed(session, owed)
    return Recipients(
        recipients=kept,
        already=set(await entry_email_status(session, edition, email)),
        counts={**counts, "unsubscribed": len(owed) - len(kept)},
        variables=variables,
    )


async def _invitations(
    session: AsyncSession, edition: WrapEdition, email: EntryEmail, path: str
) -> Recipients:
    figures, letters = await platform_year(
        session, Window(edition.window_start, edition.window_end)
    )
    approved = (
        await session.scalars(
            select(MentorProfile.user_id)
            .join(User, User.id == MentorProfile.user_id)
            .where(*invitable_mentor())
            .order_by(MentorProfile.user_id)
        )
    ).all()
    return await _found(
        session,
        edition,
        email,
        list(approved),
        {"letter_mentors": len(set(letters)), "invitees": len(approved)},
        {
            "wrap_path": path,
            "wrap_sessions": str(figures.sessions),
            "wrap_mentees": str(figures.mentees),
            "wrap_mentors": str(figures.mentors),
        },
    )


async def _readers(
    session: AsyncSession,
    edition: WrapEdition,
    email: EntryEmail,
    path: str,
    *,
    now: dt.datetime,
    app_base_url: str | None,
) -> Recipients:
    rows = await letter_rows(session, edition, now=now, app_base_url=app_base_url)
    kept = [row for row in rows if not row.excluded]
    readers = [row.wrap.mentor_id for row in kept if row.shows]
    return await _found(
        session,
        edition,
        email,
        readers,
        {
            "letter_mentors": len(rows),
            "excluded": len(rows) - len(kept),
            "without_words": sum(row.entry is None for row in kept),
            "cannot_fill": sum(row.entry is not None and bool(row.unfilled) for row in kept),
            "readers": len(readers),
        },
        {"wrap_path": path},
    )


async def recipients(
    session: AsyncSession,
    edition: WrapEdition,
    email: EntryEmail,
    path: str,
    *,
    now: dt.datetime,
    app_base_url: str | None,
) -> Recipients:
    """``edition``'s ``email`` recipients, those already queued, and what
    each email carries."""
    if edition.kind is WrapKind.PLATFORM:
        return await _invitations(session, edition, email, path)
    return await _readers(session, edition, email, path, now=now, app_base_url=app_base_url)


async def queue_emails(
    session: AsyncSession,
    edition: WrapEdition,
    email: EntryEmail,
    found: Recipients,
    *,
    allow_preview: bool,
) -> None:
    """Queue ``found``'s new ``email``s. Does not commit. ``allow_preview`` is
    kept on each row, so the send-time check asks what the queue did."""
    for mentor in found.new:
        await enqueue(
            session,
            email.notification,
            entity_type=EDITION_ENTITY,
            entity_id=edition.id,
            recipient_ids=(mentor,),
            variables={**found.variables, "kind": email.kind, "allow_preview": allow_preview},
        )
