"""Seeding a thank-you campaign's invites and pushing each to Emailit (decision 372).

`invite_candidates` reads every mentor and mentee pair's completed sessions;
`domain.thank_you_videos.choose_invites` decides who is invited;
`create_and_push_invites` writes those invites and hands each link to Emailit.

**Completed** is `session_stats.completed()` on a session that has started, and
the people are `analytics_scope.sendable`: not deleted and not internal, the
rule for anything about a person that leaves for a vendor. A review counts when
`review_stats.published` would count it: of the mentor, not withdrawn.

ONE LINK, PUSHED OR NOT THERE
=============================
The raw token exists only in memory, between its minting and Emailit's
``upload_link``. So an invite is **committed only after Emailit holds its
link**: insert, push, commit, one transaction per invite. A push that fails
rolls its invite back, and the next run mints that mentee's one link afresh;
nothing in the table is ever an invite whose link nobody received, and no
column is needed to find one. The insert is ``ON CONFLICT DO NOTHING`` on the
campaign's one-per-mentee constraint, so a mentee already invited is skipped
and never pushed again, and a second run racing this one waits on the row and
then skips it. If our commit fails after a push, Emailit holds a dead link
until the re-run's upsert replaces it.

A mentee who opted out of marketing keeps the invite (it is theirs if they
come back) and is reported; their contact is not tagged.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.core.errors import UpstreamError
from app.domain.enums import ThankYouInviteStatus
from app.domain.thank_you_videos import (
    PairStats,
    campaign_tag,
    mentor_tag,
    new_invite_token,
    upload_link,
)
from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome, AudiencesPort
from app.infra.db.analytics_scope import sendable
from app.infra.db.models.reviews import Review
from app.infra.db.models.sessions import Session
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import User
from app.infra.db.review_stats import published
from app.infra.db.session_stats import completed

__all__ = [
    "InviteCandidates",
    "Person",
    "SeedCampaign",
    "SeedReport",
    "create_and_push_invites",
    "invite_candidates",
    "invited_mentees",
]

logger = logging.getLogger(__name__)

#: The campaign's one-invite-per-mentee rule; a token clash must raise, not skip.
ONE_PER_MENTEE = "uq_thank_you_video_invites_mentee_id_campaign"

_MENTOR = aliased(User, name="ty_mentor")
_MENTEE = aliased(User, name="ty_mentee")


@dataclass(frozen=True, slots=True)
class Person:
    """What the campaign needs of somebody in a pair."""

    first_name: str | None
    last_name: str | None
    email: str
    slug: str | None


@dataclass(frozen=True, slots=True)
class InviteCandidates:
    pairs: list[PairStats]
    people: dict[UUID, Person]


@dataclass(frozen=True, slots=True)
class SeedCampaign:
    """One run's campaign: its name, Emailit audience, links' expiry and origin."""

    name: str
    audience_id: str
    expires_at: dt.datetime
    app_base_url: str


@dataclass(slots=True)
class SeedReport:
    created: int = 0
    #: Invited by an earlier run: neither written nor pushed again.
    already_invited: int = 0
    #: Created, and Emailit skipped the audience add because they opted out.
    unsubscribed: int = 0
    #: Emailit or our commit refused; nothing kept, and a re-run tries again.
    failed: int = 0
    #: The mentor has no first name for the email to say; not invited.
    no_mentor_name: int = 0


async def invite_candidates(
    session: AsyncSession, *, since: dt.datetime, now: dt.datetime
) -> InviteCandidates:
    """Every pair of sendable people with a completed session that has started,
    counted in the window from ``since`` and all time."""
    reviewed = exists().where(published(Session.mentor_id), Review.reviewed_by == Session.mentee_id)
    rows = await session.execute(
        select(
            Session.mentor_id,
            Session.mentee_id,
            func.count().filter(Session.starts_at >= since).label("in_window"),
            func.count().label("all_time"),
            reviewed.label("reviewed"),
            func.max(Session.starts_at).label("last_at"),
            _MENTOR.first_name.label("mentor_first"),
            _MENTOR.last_name.label("mentor_last"),
            _MENTOR.email.label("mentor_email"),
            _MENTOR.slug.label("mentor_slug"),
            _MENTEE.first_name.label("mentee_first"),
            _MENTEE.last_name.label("mentee_last"),
            _MENTEE.email.label("mentee_email"),
            _MENTEE.slug.label("mentee_slug"),
        )
        .join(_MENTOR, _MENTOR.id == Session.mentor_id)
        .join(_MENTEE, _MENTEE.id == Session.mentee_id)
        .where(completed(), Session.starts_at <= now, sendable(_MENTOR), sendable(_MENTEE))
        .group_by(Session.mentor_id, Session.mentee_id, _MENTOR.id, _MENTEE.id)
    )
    pairs: list[PairStats] = []
    people: dict[UUID, Person] = {}
    for row in rows:
        pairs.append(
            PairStats(
                mentor_id=row.mentor_id,
                mentee_id=row.mentee_id,
                sessions_in_window=row.in_window,
                sessions_all_time=row.all_time,
                reviewed=row.reviewed,
                last_session_at=row.last_at,
            )
        )
        people[row.mentor_id] = Person(
            row.mentor_first, row.mentor_last, row.mentor_email, row.mentor_slug
        )
        people[row.mentee_id] = Person(
            row.mentee_first, row.mentee_last, row.mentee_email, row.mentee_slug
        )
    return InviteCandidates(pairs=pairs, people=people)


async def invited_mentees(session: AsyncSession, campaign: str) -> set[UUID]:
    """The mentees the campaign already invited."""
    found = await session.scalars(
        select(ThankYouVideoInvite.mentee_id).where(ThankYouVideoInvite.campaign == campaign)
    )
    return set(found.all())


def _push(
    audiences: AudiencesPort, contact: AudienceContact, audience_id: str, tags: Sequence[str]
) -> AudienceOutcome:
    """The contact with its link, the audience, then the tags for one who is in."""
    audiences.upsert_contact(contact)
    outcome = audiences.add_to_audience(contact.email, audience_id)
    if outcome in (AudienceOutcome.ADDED, AudienceOutcome.ALREADY_SUBSCRIBED):
        audiences.add_tags(contact.email, tags)
    return outcome


async def create_and_push_invites(
    factory: async_sessionmaker[AsyncSession],
    chosen: Sequence[PairStats],
    people: Mapping[UUID, Person],
    *,
    campaign: SeedCampaign,
    audiences: AudiencesPort,
) -> SeedReport:
    """Write and push each chosen invite, one transaction each (see the module
    docstring). Never logs the token or an address."""
    report = SeedReport()
    for pair in chosen:
        mentor, mentee = people[pair.mentor_id], people[pair.mentee_id]
        mentor_name = (mentor.first_name or "").strip()
        if not mentor_name:
            report.no_mentor_name += 1
            continue
        token, digest = new_invite_token()
        contact = AudienceContact(
            email=mentee.email,
            first_name=mentee.first_name,
            last_name=mentee.last_name,
            custom_fields={
                "mentor_first_name": mentor_name,
                "upload_link": upload_link(campaign.app_base_url, token),
                "campaign": campaign.name,
            },
        )
        tags = (mentor_tag(mentor.slug, pair.mentor_id), campaign_tag(campaign.name))
        try:
            async with factory() as session:
                inserted = await session.scalar(
                    insert(ThankYouVideoInvite)
                    .values(
                        campaign=campaign.name,
                        mentee_id=pair.mentee_id,
                        mentor_id=pair.mentor_id,
                        token_hash=digest,
                        expires_at=campaign.expires_at,
                        status=ThankYouInviteStatus.INVITED,
                    )
                    .on_conflict_do_nothing(constraint=ONE_PER_MENTEE)
                    .returning(ThankYouVideoInvite.id)
                )
                if inserted is None:
                    report.already_invited += 1
                    continue
                outcome = await asyncio.to_thread(
                    _push, audiences, contact, campaign.audience_id, tags
                )
                if outcome is AudienceOutcome.NOT_CONFIGURED:
                    raise UpstreamError("emailit is not configured")
                await session.commit()
        except (UpstreamError, SQLAlchemyError) as exc:
            logger.warning(
                "thank-you invite for mentee %s not created: %s",
                pair.mentee_id,
                type(exc).__name__,
            )
            report.failed += 1
            continue
        report.created += 1
        if outcome is AudienceOutcome.SKIPPED_UNSUBSCRIBED:
            report.unsubscribed += 1
        logger.info("thank-you invite created for mentee %s", pair.mentee_id)
    return report
