"""Recording a mentor's status transitions, and reading their history.

**Everything here writes an event and nothing writes a status column.**
`trg_apply_mentor_status` projects each event onto `mentor_profiles`, so the
column follows without any caller remembering to update it. That is the whole
design: a helper everybody must remember to call is what this repository has
been burned by four times, starting with `deleted_at IS NULL` typed into five
statements and missed on the fifth.

It lives apart from `admin_store` because both sides use it — an admin
approving, declining or unlisting, and a mentor pausing themselves. A module
named for the actor would have one of them importing the other's.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    and_,
    exists,
    func,
    insert,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.errors import (
    MentorApplicationNotSubmittedError,
    MentorPausedThemselvesError,
    ValidationError,
)
from app.domain.analytics_events import AnalyticsEvent
from app.domain.enums import (
    ApprovalStatus,
    ListingStatus,
    MentorStatusType,
    PauseReason,
    UnlistedReason,
)
from app.domain.listing import (
    RETURN_ON_POINTER,
    first_reminder_stage,
    return_on_problem,
    stage_before,
    stage_missed,
)
from app.domain.notifications import Notification, team_note_variables
from app.infra.db.mentor_listing import (
    newest_unlisting_is_self,
    paused_by_mentor,
    paused_on,
    pending_after_claim,
    reminder_eligible,
    return_reminder_due,
)
from app.infra.db.models.mentoring import MentorProfile, MentorStatusEvent
from app.infra.db.models.user import User
from app.infra.db.outbox import enqueue, enqueue_analytics
from app.infra.db.predicates import (
    LIVE,
    application_in_review,
    application_submitted,
    mentor_approved,
    mentor_listed,
)
from app.infra.db.public_visibility import mentor_is_published


async def _approval_before(session: AsyncSession, user_id: UUID) -> str | None:
    """This mentor's current approval status, or ``None`` if there is no profile.

    **Read before the decision is recorded**, because that is the only moment
    the previous state is still knowable: `trg_apply_mentor_status` projects
    each event onto the column, so by the time `record` returns the column
    already says what was just decided.

    It is what makes deciding twice quiet. The endpoint does not refuse a second
    decision — the event log is an append-only record of what admins did, and an
    admin approving an already-approved mentor genuinely did that — but the
    *mentor* has no news, and telling them again is the failure an admin who
    double-clicks would cause.
    """
    return (
        await session.execute(
            select(MentorProfile.approval_status).where(
                MentorProfile.user_id == user_id, MentorProfile.deleted_at.is_(None)
            )
        )
    ).scalar_one_or_none()


async def record(
    session: AsyncSession,
    *,
    user_id: UUID,
    status_type: MentorStatusType,
    created_by: UUID | None,
    reason: str | None = None,
) -> bool:
    """Write one transition. ``False`` when there is no such mentor profile.

    The status column is **not** touched here. The trigger does it, which is why
    the test for this inserts an event directly rather than calling this
    function — otherwise a broken trigger and a working caller look identical.
    """
    if not await lock_mentor(session, user_id):
        return False
    # Read under the lock and before the insert, since the trigger projects it:
    # listing a mentor who is already listed is a record, not supply going live.
    goes_live = status_type is MentorStatusType.LISTED and not await _profile_flag(
        session, user_id, mentor_listed()
    )

    written_at = await session.scalar(
        insert(MentorStatusEvent)
        .values(
            mentor_user_id=user_id,
            status_type=status_type,
            reason=reason,
            created_by=created_by,
            # **Clock time, not the transaction's start.** Transitions on one
            # mentor are serialised by the row lock above, and stamping when the
            # event is written — after the lock — keeps "newest" equal to "last
            # committed". `now()` would let a transaction that started first but
            # waited on the lock look older than the one it followed.
            created_at=func.clock_timestamp(),
        )
        .returning(MentorStatusEvent.created_at)
    )
    # Supply going live, as analytics counts it (PRD 30), at the event's time.
    if goes_live and written_at is not None:
        await enqueue_analytics(session, AnalyticsEvent.MENTOR_LISTED, user_id, {}, at=written_at)
    # A `listed` event also clears the pause's return date — in the projection
    # trigger, so a listing written by any path ends the pause (#226).
    return True


async def lock_mentor(session: AsyncSession, user_id: UUID) -> bool:
    """Lock this mentor's live profile row for the transition. ``False`` if none.

    **Every transition takes it first**, so two on one mentor run one after the
    other and a decision read before writing — the pause guard — cannot be
    overtaken by an admin's unlisting committing in between (#225).
    """
    # The account's row as well as the profile's: a mentor whose account is
    # soft-deleted after the caller was authenticated has no transition left
    # to make, and holding the user row stops the delete crossing the write.
    found = await session.execute(
        select(MentorProfile.user_id)
        .join(User, User.id == MentorProfile.user_id)
        .where(MentorProfile.user_id == user_id, MentorProfile.deleted_at.is_(None), LIVE)
        .with_for_update()
    )
    return found.first() is not None


async def _set_return(
    session: AsyncSession,
    user_id: UUID,
    return_on: dt.date | None,
    stage: int | None,
    reason: PauseReason | None,
    note: str | None,
) -> bool:
    """Set the pause's return date, its first pending reminder and, when one is
    sent, its reason and note (decision 390). ``False`` if gone."""
    values: dict[str, Any] = {"return_on": return_on, "return_reminder_stage": stage}
    if reason is not None:
        values |= {"pause_reason": reason, "pause_note": note}
    changed = await session.execute(
        update(MentorProfile)
        .where(MentorProfile.user_id == user_id, MentorProfile.deleted_at.is_(None))
        .values(**values)
    )
    return bool(changed.rowcount)  # type: ignore[attr-defined]


async def decide(
    session: AsyncSession,
    *,
    user_id: UUID,
    admin_id: UUID,
    approved: bool,
    note: str | None = None,
) -> bool:
    """Approve or decline, and list or unlist to match.

    **Two events, not one.** Approval and listing are separate dimensions, and a
    row that stated both would have to copy one forward — which is how two
    concurrent transitions record a state that never existed. Writing them as
    two facts costs one insert and keeps every row true on its own.

    ``note`` is the team's note to the mentor (decision 350), either way: kept
    on the decision's event, which already says who and when, and sent in the
    email as `team_note`. The listing event keeps its own reason.
    """
    # Locked before the approval is read, so an account deleted meanwhile is
    # absent here rather than a decision that reports success and records
    # nothing (`record` would then refuse both events).
    if not await lock_mentor(session, user_id):
        return False
    before = await _approval_before(session, user_id)
    if before is None:
        return False
    # On what was submitted, never on a draft (#660): approving one listed a
    # mentor with nothing to book. Only an undecided one: a decided mentor may
    # be decided again, including one a draft approval let through before.
    if before == ApprovalStatus.PENDING.value and not await _profile_flag(
        session, user_id, application_submitted()
    ):
        raise MentorApplicationNotSubmittedError("the mentor has not submitted an application")

    await record(
        session,
        user_id=user_id,
        status_type=MentorStatusType.APPROVED if approved else MentorStatusType.DECLINED,
        created_by=admin_id,
        reason=note,
    )
    await record(
        session,
        user_id=user_id,
        status_type=MentorStatusType.LISTED if approved else MentorStatusType.UNLISTED,
        created_by=admin_id,
        reason=None if approved else UnlistedReason.NEVER_APPROVED.value,
    )
    if not approved:
        # A decline ends the approval that was seen, so a later approval shows
        # its screen again (Mentor Onboarding B3). Not a projected column: the
        # trigger owns only the two statuses (#73).
        await session.execute(
            update(MentorProfile)
            .where(MentorProfile.user_id == user_id)
            .values(approved_seen_at=None)
        )

    # **After the decision, and only when it is news.** After, because a message
    # about a write that failed is worse than silence — they are one transaction,
    # so neither can happen without the other. Only when it changed, because the
    # endpoint permits a second decision and an admin who double-clicks must not
    # send a second email.
    #
    # `recipients` is not used and cannot be: it answers *which party to a
    # session*, and raises for a message that is not about one. There is a single
    # recipient here and it is the applicant.
    decided = ApprovalStatus.APPROVED if approved else ApprovalStatus.DECLINED
    if before != decided.value:
        # The note as `team_note`, on any decision (decision 350). A decline
        # also keeps `reason`, empty without a note: the live template reads
        # it as `declineReason`.
        variables = team_note_variables(note)
        if not approved:
            variables["reason"] = note or ""
        await enqueue(
            session,
            Notification.MENTOR_APPROVED if approved else Notification.MENTOR_DECLINED,
            entity_type="mentor_profile",
            entity_id=user_id,
            recipient_ids=(user_id,),
            variables=variables or None,
        )
    return True


async def approve_application(
    session: AsyncSession, *, user_id: UUID, admin_id: UUID, note: str | None = None
) -> bool:
    """Approve one application that is still in review; ``False`` otherwise.

    The bulk approve's unit (decision 298): `decide` itself approves any live
    profile, but a bulk action over checked rows must not approve a draft, an
    already-approved mentor or a declined one that a stale screen still showed.
    Locked first, so the review state read is the one the decision lands on.
    """
    if not await lock_mentor(session, user_id):
        return False
    if not await _profile_flag(session, user_id, and_(*application_in_review())):
        return False
    return await decide(session, user_id=user_id, admin_id=admin_id, approved=True, note=note)


def _pause_is_news() -> ColumnElement[bool]:
    """An admin's unlisting would take an approved mentor off Explore, or over
    their own pause: what the paused email reports. Not when an admin's pause
    already stands, and never for a mentor who was not approved."""
    return or_(mentor_is_published(), and_(mentor_approved(), paused_by_mentor()))


async def set_listing(
    session: AsyncSession,
    *,
    user_id: UUID,
    admin_id: UUID,
    listed: bool,
    reason: str | None = None,
) -> bool:
    """An admin listing or unlisting a mentor, without touching their approval.

    This is the transition that made the log necessary: before it, listing only
    ever moved as a side effect of a decision, so "who unlisted this" was always
    derivable from the approval. It no longer is.

    **Listing a mentor who paused themselves is refused** (decision 298): only
    they resume their own pause (#75), and an admin relisting them would put
    somebody on Explore who asked to be off it. An admin's pause over theirs
    replaces it, and resuming that relists them: the admin's is the standing
    decision, and refusing it would leave nobody able to resume them. **Unlisting tells the mentor**
    with `MENTOR_PAUSED_BY_ADMIN` when it is news (`_pause_is_news`), in the
    same transaction as the event (#158); the reason stays with admins.
    """
    if not await lock_mentor(session, user_id):
        return False
    if listed and await _profile_flag(session, user_id, paused_by_mentor()):
        raise MentorPausedThemselvesError("this mentor paused themselves; only they can resume")
    news = not listed and bool(await _profile_flag(session, user_id, _pause_is_news()))
    await record(
        session,
        user_id=user_id,
        status_type=MentorStatusType.LISTED if listed else MentorStatusType.UNLISTED,
        created_by=admin_id,
        reason=reason if not listed else None,
    )
    if news:
        await enqueue(
            session,
            Notification.MENTOR_PAUSED_BY_ADMIN,
            entity_type="mentor_profile",
            entity_id=user_id,
            recipient_ids=(user_id,),
        )
    return True


def _unlisted_by_someone_else() -> ColumnElement[bool]:
    """Currently unlisted by an admin (or a decline): the pause guard's refusal.

    A new profile's default `unlisted` has no unlisting event at all, so a
    pending applicant may still pause — the guard refuses an *admin's* unlisting,
    not the starting state.
    """
    event = aliased(MentorStatusEvent)
    has_unlisting = exists(
        select(event.id)
        .where(
            event.mentor_user_id == MentorProfile.user_id,
            event.status_type == MentorStatusType.UNLISTED,
        )
        .correlate(MentorProfile)
    )
    return and_(
        MentorProfile.listing_status == ListingStatus.UNLISTED,
        has_unlisting,
        not_(newest_unlisting_is_self()),
    )


async def _profile_flag(session: AsyncSession, user_id: UUID, flag: Any) -> bool | None:
    """One flag about this mentor's live profile, or ``None`` with no profile."""
    row = (
        await session.execute(
            select(flag).where(MentorProfile.user_id == user_id, MentorProfile.deleted_at.is_(None))
        )
    ).first()
    return None if row is None else bool(row[0])


async def unlisted_by_someone_else(session: AsyncSession, user_id: UUID) -> bool:
    """Whether a pause must be refused: an admin's unlisting stands (#75)."""
    return bool(await _profile_flag(session, user_id, _unlisted_by_someone_else()))


#: What a pause attempt came to.
PauseOutcome = Literal["paused", "refused", "absent"]


async def pause(
    session: AsyncSession,
    *,
    user_id: UUID,
    now: dt.datetime,
    return_on: dt.date | None = None,
    reason: PauseReason | None = None,
    note: str | None = None,
) -> PauseOutcome:
    """A mentor taking themselves out of the listing, optionally saying when
    they expect to be back.

    `created_by` is the mentor: they are the actor, and with the reason that is
    what distinguishes this from an admin unlisting the same row.

    **`refused` while an admin's unlisting stands** (#225): pausing over it would
    make the newest unlisting the mentor's own and launder it into a resume. The
    profile row is locked **before** that check and held through the write, so
    an admin's unlisting cannot commit in between.

    **Already paused by themselves: only the date changes.** "Change return
    date" calls this again, and a second `unlisted` event would record a
    transition that never happened. **The reason goes with the date** (decision
    390): sent, it replaces the reason and note; omitted, they stay.
    """
    if not await lock_mentor(session, user_id):
        return "absent"
    if await unlisted_by_someone_else(session, user_id):
        return "refused"
    # **The write flow enforces the date rule, not the transport** — any caller
    # of `pause` gets it. The mentor's today is theirs, so it is read here.
    local_now = await local_time(session, user_id, now)
    if local_now is None:
        return "absent"
    problem = return_on_problem(return_on, local_now.date())
    if problem is not None:
        raise ValidationError(problem, field_errors=((RETURN_ON_POINTER, problem),))
    already = await _profile_flag(session, user_id, paused_by_mentor())
    if not already:
        await record(
            session,
            user_id=user_id,
            status_type=MentorStatusType.UNLISTED,
            created_by=user_id,
            reason=UnlistedReason.MENTOR_PAUSED.value,
        )
    # The stages start again for this pause, dated or not, skipping any
    # already behind us. An undated pause counts from when it began, which the
    # event log holds — so re-pausing keeps the original start.
    began = (
        await session.execute(
            select(paused_on())
            .select_from(MentorProfile)
            .join(User, User.id == MentorProfile.user_id)
            .where(MentorProfile.user_id == user_id)
        )
    ).scalar_one()
    stage = first_reminder_stage(return_on=return_on, paused_on=began, local_now=local_now)
    if not await _set_return(session, user_id, return_on, stage, reason, note):
        return "absent"
    return "paused"


async def local_time(session: AsyncSession, user_id: UUID, now: dt.datetime) -> dt.datetime | None:
    """This user's wall-clock time in their own zone (naive), or ``None`` with no
    live account.

    A return date is a date in the mentor's zone, so "after today" has to be
    their today — UTC's would refuse a mentor in Auckland their own tomorrow —
    and which reminder stages are still ahead is measured on the same clock.
    """
    row = (
        await session.execute(
            select(func.timezone(User.timezone, now)).where(User.id == user_id, LIVE)
        )
    ).first()
    return None if row is None else row[0]


async def remind_returning_mentors(session: AsyncSession, *, now: dt.datetime) -> int:
    """Queue each self-paused mentor's return reminder whose stage has come.

    **A reminder, never a switch** (Calendar request, 2026-10-01): nobody is
    relisted here. One template on two cadences (`domain.listing`): a dated
    pause at 7, 3 and 0 days before its date, an undated one at 30 and 59 days
    after it began — each at `RETURN_REMINDER_HOUR` in the mentor's own zone,
    the first hourly run at or after it, while they are still paused by
    themselves.

    **Claimed in one `UPDATE … RETURNING`**, which is what makes each stage
    send once: the claim moves the pending stage past the latest due one, so
    two overlapping runs cannot both claim it, a re-run finds it moved on, and
    a run after a gap sends only the current stage — and nothing at all if
    that stage's day has gone. Returns how many were queued. Does not commit.
    """
    claimed = (
        await session.execute(
            update(MentorProfile)
            .where(
                User.id == MentorProfile.user_id,
                reminder_eligible(),
                MentorProfile.return_reminder_stage.is_not(None),
                return_reminder_due(now),
            )
            # Past the **latest** due stage, so a run after a gap sends only
            # the current one: never "7 days" late with "3 days" an hour after.
            .values(return_reminder_stage=pending_after_claim(now))
            .returning(
                MentorProfile.user_id,
                MentorProfile.return_on,
                MentorProfile.return_reminder_stage,
                paused_on(),
                func.timezone(User.timezone, now),
            )
        )
    ).all()
    queued = 0
    for user_id, return_on, pending, began, local_now in claimed:
        dated = return_on is not None
        sent = stage_before(pending, dated=dated)
        # Its day already gone (the job was down): claimed past, never sent.
        if stage_missed(sent, return_on=return_on, paused_on=began, local_now=local_now):
            continue
        queued += 1
        variables = (
            {"return_on": return_on.isoformat(), "stage": str(sent), "days_until_return": str(sent)}
            if dated
            else {"return_on": "", "stage": str(sent), "days_paused": str(sent)}
        )
        await enqueue(
            session,
            Notification.MENTOR_RETURN_REMINDER,
            entity_type="mentor_profile",
            entity_id=user_id,
            recipient_ids=(user_id,),
            variables=variables,
        )
    return queued


async def may_self_resume(session: AsyncSession, user_id: UUID) -> bool:
    """Whether this mentor may put themselves back on the list.

    **Only if they were the one who took themselves off** (`newest_unlisting_is_self`).
    Otherwise a suspension is a button the suspended person can press — and an
    admin unlisting somebody for review would be undone by the person under
    review.

    Approval matters too: a mentor who was never approved has nothing to return
    to, and relisting them would put an unapproved profile in the directory.
    """
    allowed = and_(mentor_approved(), newest_unlisting_is_self())
    return bool(await _profile_flag(session, user_id, allowed))


async def resume(session: AsyncSession, *, user_id: UUID) -> bool:
    """A mentor returning to the listing after pausing themselves."""
    return await record(
        session,
        user_id=user_id,
        status_type=MentorStatusType.LISTED,
        created_by=user_id,
    )


async def history(
    session: AsyncSession,
    user_id: UUID,
    *,
    limit: int,
    kinds: Sequence[MentorStatusType] = (),
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """One mentor's transitions, newest first, narrowed by kind and by date.

    **The filters are optional and compose.** A reviewer asking *"why was this
    mentor unlisted in March"* is filtering both at once, and a log you can only
    read whole is a log nobody reads past the first page.

    ``kinds`` empty means every kind, which is what a caller who sends no
    ``status`` gets. Spelled as an empty sequence rather than ``None`` because
    "no filter" and "filter by nothing" would otherwise be the same value with
    opposite meanings — and the second is what a client sending an empty list
    means, which is a request for no rows.

    **The window is half-open, ``[since, until)``**, so two adjacent ranges
    partition the log with no row in both and none missed. A closed upper bound
    would return an event landing exactly on midnight in both March and April.

    Served by ``ix_mentor_status_events_mentor``, which is ``(mentor_user_id,
    created_at DESC)`` — the date range rides the index and the kind filter is a
    residual predicate over what is left, which at a few dozen events per mentor
    is the right way round.
    """
    statement = (
        select(
            MentorStatusEvent.id,
            MentorStatusEvent.status_type,
            MentorStatusEvent.reason,
            MentorStatusEvent.created_at,
            MentorStatusEvent.created_by,
            User.email.label("created_by_email"),
        )
        .outerjoin(User, User.id == MentorStatusEvent.created_by)
        .where(MentorStatusEvent.mentor_user_id == user_id)
    )
    if kinds:
        statement = statement.where(MentorStatusEvent.status_type.in_(tuple(kinds)))
    if since is not None:
        statement = statement.where(MentorStatusEvent.created_at >= since)
    if until is not None:
        statement = statement.where(MentorStatusEvent.created_at < until)

    statement = statement.order_by(MentorStatusEvent.created_at.desc()).limit(limit)
    return [dict(row) for row in (await session.execute(statement)).mappings()]
