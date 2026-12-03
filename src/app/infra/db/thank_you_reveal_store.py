"""What a mentor's thank-you reveal reads (decision 373).

**Every statement names the caller**: eligibility is the caller's own
delivered sessions, and the clips are those whose ``mentor_id`` is the caller,
in the statement, never filtered after it (CLAUDE.md non-negotiable 5).
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.domain.enums import ThankYouInviteStatus
from app.infra.db.models.sessions import Session
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import User
from app.infra.db.predicates import live
from app.infra.db.review_authors import last_initial
from app.infra.db.session_stats import delivered

__all__ = ["RevealClip", "approved_clips", "has_delivered"]

_MENTEE = aliased(User, name="mentee")


@dataclass(frozen=True, slots=True)
class RevealClip:
    """One approved clip, as the mentor's player shows it."""

    video_playback_id: str
    mentee_first_name: str | None
    mentee_last_initial: str | None
    duration_seconds: int | None


async def has_delivered(session: AsyncSession, mentor_id: UUID) -> bool:
    """Whether ``mentor_id`` ever delivered a session: `session_stats.delivered`,
    the profile's and the card's own *completed*."""
    found = await session.execute(select(exists(select(Session.id).where(delivered(mentor_id)))))
    return bool(found.scalar_one())


async def approved_clips(
    session: AsyncSession, mentor_id: UUID, *, campaign: str
) -> list[RevealClip]:
    """``mentor_id``'s approved clips in ``campaign`` from mentees still live,
    the first approved first. **Only `approved` reaches a mentor** (decision
    372), so a withdrawn clip, however it was reviewed before, never does."""
    invite = ThankYouVideoInvite
    rows = await session.execute(
        select(
            invite.video_playback_id,
            _MENTEE.first_name,
            last_initial(_MENTEE.last_name),
            invite.duration_seconds,
        )
        .join(_MENTEE, _MENTEE.id == invite.mentee_id)
        .where(
            invite.mentor_id == mentor_id,
            invite.campaign == campaign,
            invite.status == ThankYouInviteStatus.APPROVED,
            invite.video_playback_id.is_not(None),
            live(_MENTEE),
        )
        .order_by(invite.reviewed_at, invite.id)
    )
    return [
        RevealClip(
            video_playback_id=str(playback_id),
            mentee_first_name=first_name,
            mentee_last_initial=initial,
            duration_seconds=duration,
        )
        for playback_id, first_name, initial, duration in rows
    ]
