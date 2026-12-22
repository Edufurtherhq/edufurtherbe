"""Every member mirrored as an Emailit contact (decision 377): reads and sends.

**Queued in the outbox, never sent in the request.** A sign-up, an onboarding
or a name change writes one `outbox_events` row bound for
`Channel.EMAILIT_MEMBER` in its own transaction (`enqueue_member_sync`), so
nobody waits on Emailit and a refusal is retried by the hourly
`sync-emailit-members` job. The row
carries only the member's id: **the contact is computed when it is sent**, from
the database as it is then, so a burst of changes is one sync and a retry never
sends a stale name. A member with a pending row gets no second one.

**Who is mirrored is `analytics_scope.sendable`** (not deleted, not internal),
the rule for anything about a person that leaves for a vendor. A member who is
not sendable is taken out of both audiences but their contact is kept, so a
workspace-wide unsubscribe survives a restore; the purge deletes it (and drops
the pending rows, `outbox.forget_unsent_about`). An erased account is skipped.

**Opt-outs are Emailit's and are never undone**: the adapter never resubscribes
anybody and leaves an unsubscribed membership in place. Names are escaped by
`escaped_variables`, since Emailit renders values raw. Logs carry ids only.

The nightly `reconcile-emailit-members` job (`reconcile_members`) lists both
audiences, compares them with the database and queues a sync for each member
who drifted, so a writer that queued nothing is caught within a day; a
member opted out of everything is recorded (`OPTED_OUT`) and settled, as is,
outside production, a member whose address is not listed
(`OUTSIDE_PRODUCTION`, decision 378) until it is. The
same run, against empty audiences, is the backfill.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Collection, Iterator, Sequence
from dataclasses import replace
from typing import Any
from uuid import UUID

from sqlalchemy import Uuid, and_, column, exists, false, literal, or_, select, true, values
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession
from sqlalchemy.orm import aliased

from app.core.config import Settings, member_sync_gaps
from app.core.errors import UpstreamError
from app.domain.emails import normalise_email
from app.domain.enums import PrimaryRole
from app.domain.member_sync import (
    MemberAudiences,
    MemberContact,
    MemberFacts,
    Milestone,
    ObservedContact,
    ObservedSubscriber,
    drifted,
    member_contact,
)
from app.domain.notifications import Channel
from app.domain.sessions import BOOKED_NOT_CANCELLED_STATUSES
from app.infra.clients.emailit_audiences import AudienceContact, AudienceOutcome, AudiencesPort
from app.infra.clients.notifications import escaped_variables
from app.infra.clients.shared_platforms import Reach, recipient_guard
from app.infra.db.analytics_features import is_sign_up
from app.infra.db.analytics_scope import sendable
from app.infra.db.chunks import chunked
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.platform import OutboxEvent
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User, UserOnboarding
from app.infra.db.predicates import (
    application_approved,
    application_submitted,
    has_mentee_goal,
    live,
    onboarded,
)
from app.infra.db.session_stats import attended_by, missed_by

__all__ = [
    "MEMBER_SYNC_EVENT",
    "OPTED_OUT",
    "OUTSIDE_PRODUCTION",
    "SYNC_COUNTS",
    "SyncOutcome",
    "enqueue_member_sync",
    "member_audiences",
    "member_facts",
    "push_member",
    "reconcile_members",
    "sync_member",
]

logger = logging.getLogger(__name__)

#: The `outbox_events.event_type` of a member sync.
MEMBER_SYNC_EVENT = "emailit_member_sync"

#: The `error_detail` of a sync Emailit took no subscription from: the
#: contact opted out of everything (decision 377). The reconcile reads it.
OPTED_OUT = "opted out"
#: The `error_detail` of a sync the guard sent nothing of: outside production,
#: an address not listed (decision 378). The reconcile reads it.
OUTSIDE_PRODUCTION = "outside production"


class SyncOutcome:
    SYNCED = "synced"
    REMOVED = "removed"
    SKIPPED = "skipped"
    #: Synced, but Emailit took no subscription: they opted out (`OPTED_OUT`).
    OPTED_OUT = "opted_out"
    #: Nothing sent: outside production, not listed (`OUTSIDE_PRODUCTION`).
    OUTSIDE_PRODUCTION = "outside_production"


#: What a drain counts, in the order the backfill prints them.
SYNC_COUNTS = (
    SyncOutcome.SYNCED,
    SyncOutcome.REMOVED,
    SyncOutcome.SKIPPED,
    SyncOutcome.OPTED_OUT,
    SyncOutcome.OUTSIDE_PRODUCTION,
    "failed",
)


def member_audiences(settings: Settings) -> MemberAudiences | None:
    """This environment's two audiences while the sync is on and ready, else
    ``None``: nothing is queued or sent."""
    complete = settings.emailit_member_audience_complete_id
    incomplete = settings.emailit_member_audience_incomplete_id
    if not settings.emailit_member_sync_enabled or member_sync_gaps(settings):
        return None
    if not (complete and incomplete):  # pragma: no cover - `member_sync_gaps` decided
        return None
    return MemberAudiences(
        complete=complete, incomplete=incomplete, lifecycle_from=settings.emailit_lifecycle_from
    )


async def enqueue_member_sync(
    session: AsyncSession | AsyncConnection, user_ids: Collection[UUID], *, settings: Settings
) -> None:
    """Queue a sync of each member, in the caller's transaction. Does not
    commit. **The one way in**, for a request, a job or a script.

    **Off queues nothing.** A member whose pending row no drain holds gets no
    second one: the row is computed when sent, so it already carries this
    change. **A row a drain holds is not enough** (it may have read the member
    already and is about to mark it sent), so the check takes the pending rows
    `SKIP LOCKED` and a member whose row is held gets a fresh one. Ids that
    are no user are dropped.
    """
    if not settings.emailit_member_sync_enabled or not user_ids:
        return
    for chunk in chunked(list(set(user_ids))):
        await _enqueue_chunk(session, chunk)


async def _enqueue_chunk(session: AsyncSession | AsyncConnection, chunk: Sequence[UUID]) -> None:
    """`enqueue_member_sync` for one chunk: a backfill passes every member,
    and one statement past asyncpg's 32,767 parameters is refused."""
    wanted = set(chunk)
    covered = await session.execute(
        select(OutboxEvent.entity_id)
        .where(
            OutboxEvent.entity_type == "user",
            OutboxEvent.entity_id.in_(wanted),
            OutboxEvent.destination == Channel.EMAILIT_MEMBER,
            OutboxEvent.status == "pending",
        )
        .with_for_update(skip_locked=True)
    )
    wanted -= set(covered.scalars())
    if not wanted:
        return
    ids = values(column("user_id", Uuid), name="members").data([(i,) for i in wanted])
    await session.execute(
        insert(OutboxEvent).from_select(
            ["event_type", "entity_type", "entity_id", "destination"],
            select(
                literal(MEMBER_SYNC_EVENT),
                literal("user"),
                ids.c.user_id,
                literal(Channel.EMAILIT_MEMBER.value),
            ).join(User, User.id == ids.c.user_id),
        )
    )


#: Another live account holding the same address.
_OTHER = aliased(User)
#: An approved mentor (a role fact and a milestone): one expression for both.
_APPROVED = exists().where(MentorProfile.user_id == User.id, *application_approved())


def _mirrorable() -> list[Any]:
    """Accounts this sync acts on. **Not an erased one** (the purge has done
    its part), and not a deleted one whose address a live account now holds:
    that contact is the live member's, as at the purge (`_contact_address`)."""
    erased = and_(User.deleted_at.is_not(None), User.deletion_purge_at.is_(None))
    shared = exists().where(_OTHER.email == User.email, _OTHER.id != User.id, live(_OTHER))
    return [~erased, or_(live(User), ~shared)]


def _milestones() -> dict[Milestone, Any]:
    """Each lifecycle milestone as a predicate on the enclosing ``users`` row,
    from the predicates every other reader uses (decision 380)."""

    def by_either(recorded: Any) -> Any:
        # The party is the session's own column, as `missed_by` asks: it
        # correlates to `sessions` only, so `User.id` would match anyone.
        return exists().where(
            or_(
                and_(Session.mentee_id == User.id, recorded(Session.mentee_id)),
                and_(Session.mentor_id == User.id, recorded(Session.mentor_id)),
            )
        )

    return {
        Milestone.ONBOARDING_STARTED: exists().where(UserOnboarding.user_id == User.id),
        Milestone.MENTOR_APPLIED: exists().where(
            MentorProfile.user_id == User.id,
            application_submitted(),
            MentorProfile.deleted_at.is_(None),
        ),
        Milestone.MENTOR_APPROVED: _APPROVED,
        # Booked once the mentor's yes is in: a request still waiting, declined
        # or expired is not a session, and a tag is never taken back.
        Milestone.FIRST_SESSION_BOOKED: exists().where(
            Session.mentee_id == User.id, Session.status.in_(BOOKED_NOT_CANCELLED_STATUSES)
        ),
        Milestone.SESSION_ATTENDED: by_either(attended_by),
        Milestone.SESSION_MISSED: by_either(missed_by),
    }


async def member_facts(
    session: AsyncSession,
    user_ids: Collection[UUID] | None = None,
    *,
    lifecycle_from: dt.datetime | None = None,
) -> dict[UUID, MemberFacts]:
    """What the sync needs of each member in ``user_ids`` (every member when
    ``None``), by id, in one statement. Names are escaped for Emailit.
    ``lifecycle_from`` is when lifecycle tags start (`MemberAudiences`)."""
    milestones = _milestones()
    # A sign-up made here (never a migrated account, whatever its date) on or
    # after the launch.
    lifecycle = (
        and_(is_sign_up(), User.created_at >= lifecycle_from)
        if lifecycle_from is not None
        else false()
    )
    rows = await session.execute(
        select(
            User.id,
            User.email,
            User.first_name,
            User.last_name,
            User.primary_role,
            sendable(User).label("sendable"),
            onboarded(User.id).label("onboarded"),
            _APPROVED.label("approved_mentor"),
            has_mentee_goal(User.id).label("has_mentee_goal"),
            lifecycle.label("lifecycle"),
            *(reached.label(milestone.name) for milestone, reached in milestones.items()),
        )
        .where(*_mirrorable(), User.id.in_(list(user_ids)) if user_ids is not None else true())
        .order_by(User.id)
    )
    found: dict[UUID, MemberFacts] = {}
    for row in rows:
        names = escaped_variables(
            {
                key: value.strip()
                for key, value in (("first", row.first_name), ("last", row.last_name))
                if value and value.strip()
            }
        )
        found[row.id] = MemberFacts(
            email=normalise_email(row.email),
            first_name=names.get("first"),
            last_name=names.get("last"),
            sendable=bool(row.sendable),
            onboarded=bool(row.onboarded),
            approved_mentor=bool(row.approved_mentor),
            has_mentee_goal=bool(row.has_mentee_goal),
            primary_role=PrimaryRole(row.primary_role),
            lifecycle=bool(row.lifecycle),
            milestones=frozenset(m for m in milestones if getattr(row, m.name)),
        )
    return found


def push_member(
    audiences: AudiencesPort,
    email: str,
    contact: MemberContact | None,
    targets: MemberAudiences,
) -> str:
    """Make Emailit match: what `sync_member` sends, in a thread. Raises on
    any refusal, so the outbox retries the whole sync; every step is safe to
    repeat.

    **Never subscribes anybody who opted out.** The adapter will not add an
    opted-out contact to an audience, and a member unsubscribed in the
    audience they leave is not added to the other: a campaign's unsubscribe
    link turns off only the audiences the contact was on, so moving them
    would subscribe them again. Both are the adapter's one opt-out rule
    (`standing`, `add_to_audience`); either one skipping is `OPTED_OUT`.
    Their fields and tags still follow."""
    if contact is None:
        for audience in (targets.complete, targets.incomplete):
            audiences.remove_from_audience(email, audience)
        return SyncOutcome.REMOVED
    audiences.upsert_contact(
        AudienceContact(
            email=email,
            first_name=contact.first_name,
            last_name=contact.last_name,
            custom_fields=contact.custom_fields,
        )
    )
    standing = audiences.standing(email, contact.leaves)
    if standing is not AudienceOutcome.SKIPPED_UNSUBSCRIBED:
        standing = audiences.add_to_audience(email, contact.audience)
        if standing is AudienceOutcome.NOT_CONFIGURED:
            raise UpstreamError("emailit is not configured")
        if standing is AudienceOutcome.SKIPPED_OUTSIDE_PRODUCTION:
            # The guard sent nothing, and the rest would send nothing either.
            return SyncOutcome.OUTSIDE_PRODUCTION
        audiences.remove_from_audience(email, contact.leaves)
    audiences.add_tags(email, sorted(contact.tags))
    if contact.untags:
        audiences.remove_tags(email, sorted(contact.untags))
    if standing is AudienceOutcome.SKIPPED_UNSUBSCRIBED:
        return SyncOutcome.OPTED_OUT
    return SyncOutcome.SYNCED


async def sync_member(
    session: AsyncSession,
    user_id: UUID,
    *,
    audiences: AudiencesPort,
    targets: MemberAudiences,
) -> str:
    """Bring one member's contact up to date from the database as it is now."""
    facts = (await member_facts(session, (user_id,), lifecycle_from=targets.lifecycle_from)).get(
        user_id
    )
    if facts is None:
        return SyncOutcome.SKIPPED
    contact = member_contact(facts, targets)
    return await asyncio.to_thread(push_member, audiences, facts.email, contact, targets)


def _observed(
    audiences: AudiencesPort, targets: MemberAudiences
) -> dict[str, dict[str, ObservedSubscriber]]:
    """Both audiences' memberships, by address then audience, each with the
    role and tags its **contact** holds: the subscriber list sends custom fields empty,
    which read as a missing role made nearly every member drift (2026-12-16)."""
    contacts = dict(audiences.listed_contacts())
    found: dict[str, dict[str, ObservedSubscriber]] = {}
    for audience in (targets.complete, targets.incomplete):
        listed: Iterator[tuple[str, ObservedSubscriber]] = audiences.subscribers(audience)
        for email, subscriber in listed:
            held = contacts.get(email, ObservedContact(role=None))
            found.setdefault(email, {})[audience] = replace(
                subscriber, role=held.role, tags=held.tags
            )
    return found


async def _settled(session: AsyncSession, reaches: Reach | None) -> set[UUID]:
    """Members whose latest sync is a recorded skip, so in neither audience and
    **settled, not drift**: Emailit took no subscription (opted out of
    everything), or outside production the guard sent nothing and still would
    (decision 378). A later sync that went through, or one still pending, or
    the address being listed since, unsettles them."""
    latest = (
        select(OutboxEvent.entity_id, OutboxEvent.status, OutboxEvent.error_detail)
        .where(
            OutboxEvent.entity_type == "user",
            OutboxEvent.destination == Channel.EMAILIT_MEMBER,
        )
        .distinct(OutboxEvent.entity_id)
        .order_by(OutboxEvent.entity_id, OutboxEvent.created_at.desc(), OutboxEvent.id.desc())
        .subquery()
    )
    found = await session.execute(
        select(latest.c.entity_id, latest.c.error_detail, User.email)
        .join(User, User.id == latest.c.entity_id)
        .where(
            latest.c.status == "skipped",
            latest.c.error_detail.in_((OPTED_OUT, OUTSIDE_PRODUCTION)),
        )
    )
    return {
        row.entity_id
        for row in found
        if row.error_detail == OPTED_OUT or (reaches is not None and not reaches(row.email))
    }


async def reconcile_members(
    session: AsyncSession,
    *,
    audiences: AudiencesPort,
    targets: MemberAudiences,
    settings: Settings,
) -> dict[str, int]:
    """Queue a sync for every member Emailit disagrees with. Does not commit.

    Counts only, never an address: ``members`` read, ``drifted`` queued, and
    ``unknown`` subscribed addresses no member here holds (left alone: the
    audiences are this environment's, so a person looks).
    """
    observed = await asyncio.to_thread(_observed, audiences, targets)
    facts = await member_facts(session, lifecycle_from=targets.lifecycle_from)
    settled = await _settled(session, recipient_guard(settings))
    stale: list[UUID] = []
    for user_id, member in facts.items():
        memberships = observed.pop(member.email, {})
        if not memberships and user_id in settled:
            continue
        if drifted(member_contact(member, targets), memberships):
            stale.append(user_id)
    await enqueue_member_sync(session, stale, settings=settings)
    unknown = sum(1 for each in observed.values() if any(o.subscribed for o in each.values()))
    if unknown:
        logger.warning("emailit member audiences hold %d unknown subscribed addresses", unknown)
    return {"members": len(facts), "drifted": len(stale), "unknown": unknown}
