"""Seeding a thank-you campaign's invites and pushing each to Emailit (decision 372).

`invite_candidates` reads every mentor and mentee pair's completed sessions;
`domain.thank_you_videos.choose_invites` decides who is invited;
`create_and_push_invites` writes those invites and hands each link to Emailit.

**Completed** is `session_stats.completed()` on a session that has started, and
the people are `analytics_scope.sendable`: not deleted and not internal, the
rule for anything about a person that leaves for a vendor. A review counts when
`review_stats.published` would count it: of the mentor, not withdrawn.

NOBODY IS EMAILED A DEAD LINK
=============================
**The Emailit automation must start on the trigger tag `SeedCampaign.trigger`
(`send_tag`: ``ty-send-<campaign>``, or ``ty-send-<campaign>-wave-<wave>`` for a
later wave, which starts its own automation), never on the audience add.** Each
invite, in order:

1. insert it and **commit**: the link it will carry now opens;
2. upsert the contact with its ``upload_link``;
3. add the contact to the campaign's audience;
4. add the mentor's and the campaign's tags;
5. **last**, the trigger tag, which starts the email.

The raw token exists only in memory, between its minting and Emailit's
``upload_link``. If any of 2-4 fails, the invite is **deleted again** in its
own transaction and counted failed, so the re-run mints a fresh link and its
upsert overwrites the old ``upload_link``; the trigger was never sent, so
nobody was emailed. If that delete fails too, the invite id is reported for
deleting by hand (`SeedReport.manual_cleanup`): left alone, every re-run
would skip it as already invited.

**A failed trigger (step 5) is not knowable**: Emailit may have applied the
tag and started the email before the error reached us. So that invite is
**kept**, its link keeps working, a re-run skips it as already invited (never
a second email), and its id is reported for checking in Emailit by hand
(`SeedReport.trigger_unknown`).

The insert is ``ON CONFLICT DO NOTHING`` on the campaign's one-per-mentee
constraint, so a mentee already invited is skipped and never pushed again.

A mentee who opted out of marketing keeps the invite (it is theirs if they
come back) and is reported; their contact is not tagged, so the automation
never starts for them. If Emailit resubscribed them and putting the opt-out
back failed (`OptOutRestoreFailedError`), the invite is **kept** so no re-run
pushes them again, and their id is reported for restoring the opt-out by hand
(`SeedReport.manual_restore`).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import delete, exists, func, select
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
    send_tag,
    session_facts,
    upload_link,
    wave_name,
)
from app.infra.clients.emailit_audiences import (
    AudienceContact,
    AudienceOutcome,
    AudiencesPort,
    OptOutRestoreFailedError,
    TriggerUnknownError,
)
from app.infra.clients.notifications import escaped_variables
from app.infra.clients.shared_platforms import Reach, withheld
from app.infra.db.analytics_scope import sendable
from app.infra.db.models.reviews import Review
from app.infra.db.models.sessions import Session
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import User
from app.infra.db.review_stats import published
from app.infra.db.session_stats import completed, counted_minutes

__all__ = [
    "InviteCandidates",
    "Person",
    "SeedCampaign",
    "SeedReport",
    "campaign_invites",
    "create_and_push_invites",
    "invite_candidates",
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
    """One run's campaign: its name, Emailit audience, links' expiry and origin,
    and the wave it is, if a later one (only its trigger tag differs).

    ``expires_at`` is ``None`` only on a dry run, which writes nothing."""

    name: str
    audience_id: str
    expires_at: dt.datetime | None
    app_base_url: str
    wave: str | None = None

    def __post_init__(self) -> None:
        # Refused at construction, never halfway through a run.
        if self.wave is not None:
            wave_name(self.wave)

    @property
    def trigger(self) -> str:
        """The tag that starts this run's Emailit automation."""
        return send_tag(self.name, self.wave)


@dataclass(slots=True)
class SeedReport:
    created: int = 0
    #: Invited by an earlier run: neither written nor pushed again.
    already_invited: int = 0
    #: Created, and Emailit skipped the audience add because they opted out.
    unsubscribed: int = 0
    #: Outside production, not listed (decision 378): no invite, nothing sent.
    outside_production: int = 0
    #: Our insert or an Emailit step refused; nothing kept, a re-run tries again.
    failed: int = 0
    #: The mentor has no first name for the email to say; not invited.
    no_mentor_name: int = 0
    #: Mentees Emailit resubscribed and whose opt-out could not be put back:
    #: restore it by hand. Their invite is kept, so no re-run pushes them again.
    manual_restore: list[UUID] = field(default_factory=list)
    #: Invites a failed push could not delete: delete them by hand, or every
    #: re-run skips their mentee as already invited.
    manual_cleanup: list[UUID] = field(default_factory=list)
    #: Invites whose trigger tag failed, so the email may or may not have
    #: started: kept, and checked in Emailit by hand.
    trigger_unknown: list[UUID] = field(default_factory=list)


async def invite_candidates(
    session: AsyncSession, *, since: dt.datetime, now: dt.datetime
) -> InviteCandidates:
    """Every pair of sendable people with a completed session that has started,
    counted in the window from ``since`` and all time, with their all-time
    minutes."""
    reviewed = exists().where(published(Session.mentor_id), Review.reviewed_by == Session.mentee_id)
    rows = await session.execute(
        select(
            Session.mentor_id,
            Session.mentee_id,
            func.count().filter(Session.starts_at >= since).label("in_window"),
            func.count().label("all_time"),
            func.sum(counted_minutes()).label("minutes"),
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
                minutes_all_time=row.minutes,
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


async def campaign_invites(session: AsyncSession, campaign: str) -> dict[UUID, UUID]:
    """The campaign's invites so far, mentee to the mentor they thank."""
    rows = await session.execute(
        select(ThankYouVideoInvite.mentee_id, ThankYouVideoInvite.mentor_id).where(
            ThankYouVideoInvite.campaign == campaign
        )
    )
    return {row.mentee_id: row.mentor_id for row in rows}


def _push(
    audiences: AudiencesPort,
    contact: AudienceContact,
    audience_id: str,
    tags: Sequence[str],
    trigger: str,
) -> AudienceOutcome:
    """Steps 2-5 of the module docstring. Raises on any refusal."""
    audiences.upsert_contact(contact)
    outcome = audiences.add_to_audience(contact.email, audience_id)
    if outcome is AudienceOutcome.NOT_CONFIGURED:
        raise UpstreamError("emailit is not configured")
    if outcome is AudienceOutcome.SKIPPED_UNSUBSCRIBED:
        return outcome
    audiences.add_tags(contact.email, tags)
    try:
        audiences.add_tags(contact.email, [trigger])
    except UpstreamError as exc:
        raise TriggerUnknownError(type(exc).__name__) from exc
    return outcome


async def _insert_invite(
    factory: async_sessionmaker[AsyncSession],
    pair: PairStats,
    digest: bytes,
    campaign: SeedCampaign,
) -> UUID | None:
    """Step 1: the invite, committed; ``None`` when the mentee already has one."""
    async with factory() as session:
        invite_id = await session.scalar(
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
        await session.commit()
    return invite_id


async def _forget_invite(factory: async_sessionmaker[AsyncSession], invite_id: UUID) -> None:
    """Undo step 1 after a failed push, in its own transaction."""
    async with factory() as session:
        await session.execute(
            delete(ThankYouVideoInvite).where(ThankYouVideoInvite.id == invite_id)
        )
        await session.commit()


async def create_and_push_invites(
    factory: async_sessionmaker[AsyncSession],
    chosen: Sequence[PairStats],
    people: Mapping[UUID, Person],
    *,
    campaign: SeedCampaign,
    audiences: AudiencesPort,
    reaches: Reach | None,
) -> SeedReport:
    """Write and push each chosen invite in the module docstring's order.
    Never logs the token or an address.

    ``reaches`` is `recipient_guard`'s answer: outside production a mentee it
    refuses gets **no invite at all**, since a link nobody can be sent would
    still make every later run skip them as invited."""
    if campaign.expires_at is None:
        raise ValueError("an invite's link needs an expiry")
    report = SeedReport()
    trigger = campaign.trigger
    for pair in chosen:
        mentor, mentee = people[pair.mentor_id], people[pair.mentee_id]
        mentor_name = (mentor.first_name or "").strip()
        if not mentor_name:
            report.no_mentor_name += 1
            continue
        if withheld(reaches, mentee.email, "emailit", "thank_you_invite"):
            report.outside_production += 1
            continue
        token, digest = new_invite_token()
        # Emailit's templates render these raw (Temple escapes nothing), so a
        # name is escaped here, by the one rule every email send uses.
        names = escaped_variables(
            {
                key: value
                for key, value in (
                    ("first_name", mentee.first_name),
                    ("last_name", mentee.last_name),
                    ("mentor_first_name", mentor_name),
                )
                if value is not None
            }
        )
        contact = AudienceContact(
            email=mentee.email,
            first_name=names.get("first_name"),
            last_name=names.get("last_name"),
            custom_fields={
                "mentor_first_name": names["mentor_first_name"],
                "upload_link": upload_link(campaign.app_base_url, token),
                "campaign": campaign.name,
                **session_facts(pair.sessions_all_time, pair.minutes_all_time),
            },
        )
        tags = (mentor_tag(mentor.slug, pair.mentor_id), campaign_tag(campaign.name))
        try:
            invite_id = await _insert_invite(factory, pair, digest, campaign)
        except SQLAlchemyError as exc:
            logger.warning(
                "thank-you invite for mentee %s not created: %s", pair.mentee_id, type(exc).__name__
            )
            report.failed += 1
            continue
        if invite_id is None:
            report.already_invited += 1
            continue
        try:
            outcome = await asyncio.to_thread(
                _push, audiences, contact, campaign.audience_id, tags, trigger
            )
        except TriggerUnknownError as exc:
            logger.error("thank-you invite %s: trigger tag outcome unknown: %s", invite_id, exc)
            report.trigger_unknown.append(invite_id)
            continue
        except OptOutRestoreFailedError:
            logger.error("thank-you invite %s: emailit opt-out needs restoring by hand", invite_id)
            report.manual_restore.append(pair.mentee_id)
            continue
        except UpstreamError as exc:
            logger.warning("thank-you invite %s not pushed: %s", invite_id, type(exc).__name__)
            report.failed += 1
            try:
                await _forget_invite(factory, invite_id)
            except SQLAlchemyError as forget:
                logger.error(
                    "thank-you invite %s left behind: %s", invite_id, type(forget).__name__
                )
                report.manual_cleanup.append(invite_id)
            continue
        report.created += 1
        if outcome is AudienceOutcome.SKIPPED_UNSUBSCRIBED:
            report.unsubscribed += 1
        logger.info("thank-you invite %s created and pushed", invite_id)
    return report
