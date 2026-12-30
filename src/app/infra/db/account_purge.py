"""Purging self-deleted accounts once their 30 days pass, and restoring one before.

`DELETE /me` stamps `deleted_at` and `deletion_purge_at` (`account_deletion.py`).
Until the purge date a super admin may restore the account; after it, the daily
job removes what the person put on the platform and anonymises the account row.

WHAT GOES AND WHAT STAYS
========================
**Goes**: the PRD's list (profile, goals, education, languages, avatar files,
the Supabase account), the contact a migrated account has at Loops and the one
at Emailit (marketing, decision 372), every thank-you clip at the video host on
an invite naming them, as mentee or as mentor (decision 372), the person
and their events in product analytics (PRD 30), and the rest
that is only theirs and that nothing kept points at: sign-in identities, calendar
tokens, social links, awards, onboarding, interest, writing-assist counts,
idempotency keys, a mentor's availability, listings, guide countries and
personal meeting links, their browsers' push subscriptions, the notices they
dismissed, their analytics
cookie answer, the days they were active (decision 342), their thank-you video
invites and those naming them as mentor (decision 372), and the analytics
events about them not yet sent. Every handle
their invite link carried goes too, and the address of the invite they arrived
through (decision 305).

**Stays, unnamed**: sessions, reviews, the reasons a party gave for missing a
session (without the note they wrote), the credit ledger and the audit logs, as
the privacy policy keeps them for 12 months. Admins' internal notes on a mentor
(`mentor_admin_notes`) are part of that record and stay as written: admins
wrote them, not the person. Their messages and files stay in the other
person's chat (ADR 0010: "You can still read your past messages"). They are
anonymised by the account
row losing its name, email, slug and sign-in: every read already shows a deleted
party as unnamed. A mentor profile and offerings stay too, because sessions and
the status log point at them, so what the mentor wrote there is cleared.

**Done is `deletion_purge_at` back to null**: a purged account is then a deleted
row with no purge date, which the job never picks up again and restore refuses.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any, Protocol
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import ConflictError, UpstreamError
from app.domain.enums import ThankYouInviteStatus
from app.domain.ports import AnalyticsSink
from app.infra.auth.admin import AdminApiError
from app.infra.clients.emailit_audiences import AudiencesPort
from app.infra.clients.loops_contacts import ContactsError
from app.infra.clients.video_host import VideoHostPort
from app.infra.db.invite_links import forget_invite_link
from app.infra.db.marketing_choices import forget_choice
from app.infra.db.models.availability import (
    AvailabilityException,
    AvailabilityRule,
    CalendarConnection,
    MentorNextAvailability,
)
from app.infra.db.models.education import EducationEntry
from app.infra.db.models.legal import AnalyticsConsent, UserLegalConsent
from app.infra.db.models.mentoring import (
    FeaturedMentor,
    MenteeGoal,
    MentorConferencingOption,
    MentorGuideCountry,
    MentorProfile,
    MentorServiceOffering,
)
from app.infra.db.models.missed_reasons import SessionMissedReason
from app.infra.db.models.notices import UserDismissedNotice
from app.infra.db.models.platform import (
    FeatureInterest,
    IdempotencyKey,
    MentorProfileShare,
    MentorProfileVisit,
    UserActivityDay,
)
from app.infra.db.models.push import PushSubscription
from app.infra.db.models.referrals import Referral
from app.infra.db.models.scholarships import UserAward
from app.infra.db.models.sessions import SessionType
from app.infra.db.models.thank_you_videos import ThankYouVideoInvite
from app.infra.db.models.user import (
    AuthIdentity,
    User,
    UserLanguage,
    UserLink,
    UserOnboarding,
    UserProfile,
)
from app.infra.db.models.wraps import MentorWrapContent, MentorWrapOverride, MentorWrapState
from app.infra.db.models.writing_assist import WritingAssistRequest
from app.infra.db.outbox import forget_unsent_about
from app.infra.db.predicates import ERASED_DOMAIN, LIVE, purge_passed, restorable
from app.infra.db.site_requests import forget_site_requests
from app.infra.db.slugs import give_slug
from app.infra.db.thank_you_video_store import (
    approved_with_mentor,
    follow_approval,
    lock_clip_assets,
)

logger = logging.getLogger(__name__)

#: How many accounts one run purges at most. A day's deletions are a handful;
#: the cap only stops a backlog becoming one run that outlives its timeout.
PURGE_BATCH = 100

#: Tables holding only this person's data, by the column naming them. Deleted
#: outright; `mentee_goals` takes its countries, needs and schools with it.
#: Conferencing options go after the offerings' references to them are cleared.
_OWN_ROWS: tuple[tuple[Any, Any], ...] = (
    (UserProfile, UserProfile.user_id),
    (AuthIdentity, AuthIdentity.user_id),
    (UserOnboarding, UserOnboarding.user_id),
    (UserLink, UserLink.user_id),
    (UserLanguage, UserLanguage.user_id),
    (EducationEntry, EducationEntry.user_id),
    (UserAward, UserAward.user_id),
    (MenteeGoal, MenteeGoal.user_id),
    (CalendarConnection, CalendarConnection.user_id),
    (WritingAssistRequest, WritingAssistRequest.user_id),
    (FeatureInterest, FeatureInterest.user_id),
    (IdempotencyKey, IdempotencyKey.user_id),
    (AvailabilityRule, AvailabilityRule.mentor_user_id),
    (AvailabilityException, AvailabilityException.mentor_user_id),
    (MentorServiceOffering, MentorServiceOffering.mentor_user_id),
    (FeaturedMentor, FeaturedMentor.mentor_user_id),
    (MentorGuideCountry, MentorGuideCountry.mentor_user_id),
    (MentorNextAvailability, MentorNextAvailability.mentor_user_id),
    (MentorConferencingOption, MentorConferencingOption.user_id),
    (PushSubscription, PushSubscription.user_id),
    (AnalyticsConsent, AnalyticsConsent.user_id),
    (UserActivityDay, UserActivityDay.user_id),
    (UserDismissedNotice, UserDismissedNotice.user_id),
    # A purged mentor's link visits and shares count nothing (decision 346).
    (MentorProfileVisit, MentorProfileVisit.mentor_user_id),
    (MentorProfileShare, MentorProfileShare.mentor_user_id),
    # A purged mentee's thank-you invites, and those naming a purged mentor
    # (decision 372); `purge_due_accounts` deleted their clips at the host first.
    (ThankYouVideoInvite, ThankYouVideoInvite.mentee_id),
    (ThankYouVideoInvite, ThankYouVideoInvite.mentor_id),
    # A purged mentor's year-end letter: its words, state and overrides (decision 379).
    (MentorWrapContent, MentorWrapContent.mentor_id),
    (MentorWrapState, MentorWrapState.mentor_id),
    (MentorWrapOverride, MentorWrapOverride.mentor_id),
)


class AuthAccounts(Protocol):
    """The Supabase Admin API, as far as the purge needs it."""

    def delete_user(self, auth_id: UUID) -> None: ...


class Contacts(Protocol):
    """Loops contacts, as far as the purge needs them."""

    def delete(self, email: str) -> None: ...


class Images(Protocol):
    """The public image bucket, as far as the purge needs it."""

    def drop_url(self, url: str) -> bool: ...


def purge_counts(*, due: int = 0, purged: int = 0, failed: int = 0) -> dict[str, int]:
    """The job's result, one shape for every path that reports it."""
    return {"due": due, "purged": purged, "failed": failed}


def _due(now: dt.datetime) -> list[Any]:
    """A self-deleted account past its purge date."""
    return [User.deleted_at.is_not(None), purge_passed(now)]


def _tombstone(user_id: UUID) -> str:
    """An address that satisfies `users`' constraints and reaches nobody:
    `.invalid` is reserved and never resolves (RFC 2606)."""
    return f"deleted-{user_id}@{ERASED_DOMAIN}"


async def purge_account(
    session: AsyncSession, user_id: UUID, *, now: dt.datetime
) -> list[str] | None:
    """Purge one account, or ``None`` if it is no longer due. Returns the image
    URLs to drop **after** the caller commits. Does not commit."""
    locked = await session.execute(
        select(User.id).where(User.id == user_id, *_due(now)).with_for_update()
    )
    if locked.first() is None:
        return None

    images = (
        await session.execute(
            select(UserProfile.avatar_url, UserProfile.banner_url).where(
                UserProfile.user_id == user_id
            )
        )
    ).first()
    # The offerings stay for their sessions: hidden, without what the mentor
    # wrote, and no longer pointing at the meeting links deleted below.
    await session.execute(
        update(SessionType)
        .where(SessionType.mentor_user_id == user_id)
        .values(
            description=None,
            conferencing_option_id=None,
            is_active=False,
            is_featured=False,
            deleted_at=now,
        )
    )
    # An approved clip to a purged mentor goes with them and stops counting:
    # once per mentee, and none while another approved clip of theirs stays.
    approved = await approved_with_mentor(session, user_id)
    for invite_id in {mentee: invite_id for invite_id, mentee in approved.items()}.values():
        await follow_approval(
            session,
            invite_id,
            ThankYouInviteStatus.APPROVED,
            ThankYouInviteStatus.WITHDRAWN,
            leaving=approved,
        )
    for model, column in _OWN_ROWS:
        await session.execute(delete(model).where(column == user_id))
    await forget_unsent_about(session, user_id)
    # Why they missed a session stays, like the session; their own words go.
    await session.execute(
        update(SessionMissedReason).where(SessionMissedReason.user_id == user_id).values(note=None)
    )
    # Why they paused stays, like the pause; their own words go (decision 390).
    await session.execute(
        update(MentorProfile).where(MentorProfile.user_id == user_id).values(pause_note=None)
    )
    # Consent stays as evidence of what was agreed; where from does not.
    await session.execute(
        update(UserLegalConsent).where(UserLegalConsent.user_id == user_id).values(ip_address=None)
    )
    # The link stays for the referrals made through it; its handles do not.
    await forget_invite_link(session, user_id)
    # The invite they arrived through stays for its referrer; their address goes.
    await session.execute(
        update(Referral).where(Referral.invitee_user_id == user_id).values(invitee_email=None)
    )
    await session.execute(
        update(MentorProfile)
        .where(MentorProfile.user_id == user_id)
        .values(headline=None, primary_study_program=None, deleted_at=now)
    )
    await session.execute(
        update(User)
        .where(User.id == user_id)
        .values(
            email=_tombstone(user_id),
            email_verified_at=None,
            first_name=None,
            last_name=None,
            slug=None,
            slug_is_placeholder=False,
            auth_id=None,
            last_active_at=None,
            deletion_purge_at=None,
        )
    )
    return [url for url in (images or ()) if url]


async def _lock_due(
    session: AsyncSession, user_id: UUID, *, now: dt.datetime
) -> tuple[UUID | None, str] | None:
    """Lock the account row if it is still due, and read what the providers need
    (`auth_id`, the real address). ``None`` once it is not: restored, or purged
    by another run. Restore's own clock may differ from this job's, so the lock,
    not the shared boundary alone, is what keeps a restored sign-in safe."""
    row = (
        await session.execute(
            select(User.auth_id, User.email).where(User.id == user_id, *_due(now)).with_for_update()
        )
    ).first()
    return None if row is None else (row.auth_id, row.email)


async def _contact_address(session: AsyncSession, user_id: UUID, email: str) -> str | None:
    """The address to delete at Loops and Emailit, unless a live account now
    holds it too: the contact would then be theirs as much as this one's."""
    shared = await session.execute(
        select(User.id).where(User.email == email, User.id != user_id, LIVE).limit(1)
    )
    return None if shared.first() is not None else email


async def purge_due_accounts(
    factory: async_sessionmaker[AsyncSession],
    *,
    admin: AuthAccounts,
    contacts: Contacts | None,
    audiences: AudiencesPort,
    video_host: VideoHostPort,
    storage: Images,
    now: dt.datetime,
    analytics: AnalyticsSink | None = None,
    dry_run: bool = False,
) -> dict[str, int]:
    """Purge every due account, one transaction each. The daily job.

    **The providers first, then ours.** The Loops and Emailit contacts are found
    by the real address and the Supabase sign-in by `auth_id`, all of which our
    purge clears, so if any provider refuses, our row is left as it was and the
    next run tries again. Already gone counts as removed at each, so a run that
    died between a provider and our commit simply finishes next time. The
    analytics person (by `users.id`, which stays) is erased the same way, so a
    refusal there defers the account like the others: an erase repeated for a
    person already gone finds nobody and is accepted. Thank-you clips are found
    through the invites the purge deletes, so a host refusal defers the account
    too; the invites stay locked until the commit, so a clip the webhook records
    meanwhile waits, then finds its invite gone and is deleted by the webhook.

    **One account's failure is that account's.** A database error rolls its
    transaction back, counts it failed and moves on: the earliest-due account is
    always taken first, so letting it end the run would stop every run behind it.

    Images go after the commit: dropped first, a failed commit would leave a
    profile pointing at nothing. `drop_url` never raises. ``contacts`` is
    ``None`` where Loops is not configured, and the contact is then kept;
    ``audiences`` is `NullAudiences` where Emailit is not, which deletes nothing;
    ``analytics`` is ``None`` while analytics is off, and nothing is erased;
    ``video_host`` is `NullVideoHost` where Mux is not, which refuses, so an
    account holding a clip waits until the host is set (none can hold one then);
    on without the erase's settings, every account is deferred until they are set.
    """
    async with factory() as session:
        due = (
            await session.scalars(
                select(User.id)
                .where(*_due(now))
                .order_by(User.deletion_purge_at, User.id)
                .limit(PURGE_BATCH)
            )
        ).all()
    counts = purge_counts(due=len(due))
    if dry_run:
        return counts

    for user_id in due:
        try:
            # **Locked before either provider is called**, and held through our
            # commit: an account restored after it was listed is skipped whole,
            # sign-in and contact included, and a restore arriving now waits.
            async with factory() as session:
                held = await _lock_due(session, user_id, now=now)
                if held is None:
                    continue
                auth_id, email = held
                address = await _contact_address(session, user_id, email)
                if address is not None:
                    if contacts is not None:
                        await asyncio.to_thread(contacts.delete, address)
                    await asyncio.to_thread(audiences.delete_contact, address)
                    # The address's marketing choice goes with its contact (decision 382).
                    await forget_choice(session, address)
                    # And the forms it sent from the public site (PRD 36).
                    await forget_site_requests(session, address)
                for asset_id in await lock_clip_assets(session, user_id):
                    await asyncio.to_thread(video_host.delete_asset, asset_id)
                if analytics is not None:
                    await asyncio.to_thread(analytics.delete_person, user_id)
                if auth_id is not None:
                    await asyncio.to_thread(admin.delete_user, auth_id)
                images = await purge_account(session, user_id, now=now)
                if images is None:  # pragma: no cover - the lock above holds the row
                    continue
                await session.commit()
        except (AdminApiError, ContactsError, UpstreamError, SQLAlchemyError) as exc:
            logger.warning("purge of account %s deferred: %s", user_id, type(exc).__name__)
            counts["failed"] += 1
            continue
        counts["purged"] += 1
        logger.info("account %s purged", user_id)
        for url in images:
            await asyncio.to_thread(storage.drop_url, url)
    return counts


async def restore_account(session: AsyncSession, user_id: UUID, *, now: dt.datetime) -> bool:
    """Undo a self-deletion while its window is open. ``False`` once the purge
    date has passed, or for an account that was never self-deleted.

    **Only the account comes back.** Sessions it ended stay ended and its expired
    credits stay expired; a mentor stays unlisted until an admin lists them
    (settled decision 274). Raises :class:`ConflictError` when the address or
    handle has since been taken by a live account. Does not commit.
    """
    try:
        restored = await session.execute(
            update(User)
            .where(User.id == user_id, *restorable(now))
            .values(deleted_at=None, deletion_purge_at=None)
            .returning(User.id)
        )
        if restored.first() is None:
            return False
        # Deleted before every account had a handle: it comes back with one.
        await give_slug(session, user_id)
    except IntegrityError as exc:
        await session.rollback()
        raise ConflictError("this account's email or handle now belongs to a live account") from exc
    return True
