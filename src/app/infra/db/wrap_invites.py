"""Inviting the mentors with no letter to the Platform wrap (decision 379).

**Who:** every approved mentor on a live profile (`application_approved`)
whom an email may be about (`sendable`: not deleted, not internal) and who
has no letter in the edition's window. The letter mentors are
`platform_year`'s own, so the two cannot disagree on who held a session.

**Once per mentor and edition.** Each invitation is an outbox row carrying
``kind``, so `uq_outbox_events_reminder` (edition, kind, recipient, channel)
turns a second run into a no-op; the hourly drain sends them, through
whichever sender ``EMAIL_TEMPLATES`` maps ``wrap_platform_invite`` to.

**Checked again when sent** (`wrap_invite_state.invite_state`): a row whose
edition stopped inviting (`domain.wraps.check_invite`), or whose mentor is no
longer approved, is skipped for good, so ``entry_email=off`` cancels the rest
rather than pausing them. Nothing is queued before ``EMAIL_TEMPLATES`` maps
the template (`check_template`).
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.mentor_stats import Window
from app.domain.notifications import Notification
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.user import User
from app.infra.db.models.wraps import WrapEdition
from app.infra.db.outbox import enqueue
from app.infra.db.wrap_invite_state import INVITE_KIND, invitable_mentor
from app.infra.db.wrap_platform import platform_year

__all__ = ["EDITION_ENTITY", "Invitations", "invitations", "queue_invites"]

#: The outbox's name for what an invitation is about.
EDITION_ENTITY = "wrap_edition"


@dataclass(frozen=True, slots=True)
class Invitations:
    """Who would be invited, and the figures each email carries."""

    invitees: list[UUID]
    already: set[UUID]
    letter_mentors: int
    variables: dict[str, str]

    @property
    def new(self) -> list[UUID]:
        return [mentor for mentor in self.invitees if mentor not in self.already]


async def invitations(session: AsyncSession, edition: WrapEdition, path: str) -> Invitations:
    """Every invitee of ``edition``, those already queued, and the figures."""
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
    lettered = set(letters)
    invitees = [mentor for mentor in approved if mentor not in lettered]
    queued = (
        await session.scalars(
            select(OutboxEvent.payload["recipient_id"].astext).where(
                OutboxEvent.entity_id == edition.id,
                OutboxEvent.event_type == Notification.WRAP_PLATFORM_INVITE,
                OutboxEvent.payload["kind"].astext == INVITE_KIND,
            )
        )
    ).all()
    return Invitations(
        invitees=invitees,
        already={UUID(str(recipient)) for recipient in queued},
        letter_mentors=len(lettered),
        variables={
            "kind": INVITE_KIND,
            "wrap_path": path,
            "wrap_sessions": str(figures.sessions),
            "wrap_mentees": str(figures.mentees),
            "wrap_mentors": str(figures.mentors),
        },
    )


async def queue_invites(
    session: AsyncSession, edition: WrapEdition, found: Invitations, *, allow_preview: bool
) -> None:
    """Queue ``found``'s new invitations. Does not commit. ``allow_preview``
    is kept on each row, so the send-time check asks what the queue did."""
    for mentor in found.new:
        await enqueue(
            session,
            Notification.WRAP_PLATFORM_INVITE,
            entity_type=EDITION_ENTITY,
            entity_id=edition.id,
            recipient_ids=(mentor,),
            variables={**found.variables, "allow_preview": allow_preview},
        )
