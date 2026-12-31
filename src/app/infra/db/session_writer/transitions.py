"""Moving a session between states: accept, decline, withdraw, cancel, and
the system's own expiry of requests nobody answered in time.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import RowMapping, and_, insert, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import (
    NO_SUCH_SESSION,
    ConflictError,
    MoveTooLateError,
    NotFoundError,
    ValidationError,
)
from app.domain.analytics_events import (
    AnalyticsEvent,
    cancelled_properties,
    session_properties,
)
from app.domain.enums import (
    ActorType,
    SessionParty,
    SessionReasonCode,
    SessionStatus,
)
from app.domain.notifications import (
    Notification,
    recipients,
)
from app.domain.refunds import RefundPolicy, never_agreed_refund, transition_refund
from app.domain.sessions import (
    CANCELLATION_CUTOFF,
    TRANSITIONS,
    ending_for,
    reason_required,
    records_unavailability,
    role_of,
    too_late_to_cancel,
)
from app.infra.clients.meetings import CalendarPort
from app.infra.db.availability_writer import block_session_window
from app.infra.db.credit_writer import refund_credit
from app.infra.db.models.sessions import (
    Session,
    SessionEvent,
)
from app.infra.db.models.user import User
from app.infra.db.outbox import enqueue, enqueue_analytics
from app.infra.db.pending_requests import awaiting_mentor, lapsed_request, upcoming_session
from app.infra.db.session_stats import canceller, party_column
from app.infra.db.session_store import is_a_party
from app.infra.db.session_writer.follow_ups import on_ended

#: What a mentor reads beside this block in their own availability.
#:
#: Free text rather than a link, because the exception carries no foreign key to
#: the session and should not: once written it is the mentor's row to keep or
#: delete, and a block that vanished when a session row changed would be a
#: surprise. The cost is that nothing can later count which blocks came from
#: cancellations.
BLOCKED_BY_CANCELLATION = "Kept from a cancelled session"

#: Which message each transition sends. Beside the transition table rather than
#: inside it, because `TRANSITIONS` is a domain rule about *what may happen* and
#: this is a fact about what the platform then says — two vocabularies that move
#: for different reasons.
TRANSITION_NOTICE = {
    "accept": Notification.REQUEST_ACCEPTED,
    "decline": Notification.REQUEST_DECLINED,
    "withdraw": Notification.REQUEST_WITHDRAWN,
    "cancel": Notification.SESSION_CANCELLED,
}


async def transition(
    session: AsyncSession,
    session_id: UUID,
    actor_id: UUID,
    action: str,
    payload: dict[str, Any],
    *,
    now: dt.datetime,
    refunds: RefundPolicy,
    offers_another_time: bool,
) -> None:
    """Move one session along, and record who moved it and why.

    **Four endpoints, one function.** The rules live in
    :data:`app.domain.sessions.TRANSITIONS`, so accepting and declining differ
    by a table row rather than by a code path — which is the only shape in which
    "a mentee may never accept their own request" is enforced once instead of
    hoped for four times.

    Raises :class:`NotFoundError` when the session is not the caller's **or the
    action is not theirs to take**. Those are one answer deliberately, following
    ``require_admin``, which answers a non-admin with *no such endpoint* rather
    than a refusal: ``/sessions/{id}/accept`` is the mentor's decision resource,
    and to a mentee it does not exist. The mentee can still read the session, so
    nothing is being hidden that they could otherwise see.

    Raises :class:`ConflictError` when the caller is the right party and the
    session is in the wrong state, and when a cancellation lands inside the
    cutoff. Raises :class:`ValidationError` for a reason code this actor may not
    give, or for none where one is required.

    **Does not commit.** The caller owns the transaction, as everything in this
    module does.

    ``offers_another_time`` is a decline or cancel that carries a suggested
    time (#339). It needs no reason code (:func:`reason_required`), and it leaves
    the message to the caller: the suggestion tells the mentee both in one email
    rather than two seconds apart. Required rather than defaulted, so every
    caller says which it is.
    """
    rule = TRANSITIONS[action]
    # **Scoped in the query on the write path**, not checked after fetching.
    # The roles this action permits are spread into the `WHERE` rather than
    # compared afterwards, so a mentee reaching a mentor's action selects
    # nothing at all.
    row = await _locked_session(
        session,
        session_id,
        or_(*(party_column(role) == actor_id for role in rule.by)),
        now=now,
    )
    if row is None:
        raise NotFoundError(NO_SUCH_SESSION)

    role = role_of(mentor_id=row["mentor_id"], actor_id=actor_id)
    _refuse_out_of_turn(row, action, role, now=now, verb=_past(action))

    reason_code = payload.get("reason_code")
    if reason_code is None:
        if reason_required(action, offers_another_time=offers_another_time):
            raise ValidationError(
                f"a reason_code is required to {action}",
                field_errors=(("/reason_code", "Choose a reason; `other` if none fits."),),
            )
    elif reason_code not in rule.reasons.get(role, frozenset()):
        # A 422 rather than silently dropping it. Each side reports with its own
        # codes, so a mentee sending the mentor's would misfile the reason — and
        # a request that was partly honoured is worse than one refused, because
        # the client believes the reason was recorded.
        raise ValidationError(
            f"{reason_code} is not a reason you may give for {action}",
            field_errors=(("/reason_code", "Not a reason your side may give."),),
        )

    await _end(
        session,
        session_id,
        row,
        actor_id=actor_id,
        role=role,
        action=action,
        reason_code=reason_code,
        reason_text=payload.get("reason_text"),
        release_slot=bool(payload.get("release_slot", True)),
        now=now,
        refunds=refunds,
        notify=not offers_another_time,
    )


async def _locked_session(
    session: AsyncSession, session_id: UUID, scope: Any, *, now: dt.datetime
) -> RowMapping | None:
    """The session as a transition reads it, locked, or ``None`` outside ``scope``.

    **Locked**, so a transition and an account deletion ending the same session
    run one after the other: the second reads the status the first wrote and is
    refused, rather than overwriting it (DELETE /me review). ``scope`` names who
    may act, in the query.
    """
    return (
        (
            await session.execute(
                select(
                    Session.status,
                    Session.starts_at,
                    Session.mentor_id,
                    Session.mentee_id,
                    Session.duration_minutes,
                    Session.session_type_id,
                    Session.topic,
                    Session.booking_message,
                    Session.entry_point,
                    # **The mentor's own zone, not the rule's.** A kept block
                    # appears on their calendar beside the ones they wrote by
                    # hand, so it is stored the way those are.
                    User.timezone,
                    # The deadline, from the one clause the sweep and `/me`
                    # also read — so a request the badge no longer counts is
                    # one the mentor can no longer answer.
                    and_(*lapsed_request(now)).label("lapsed"),
                )
                .join(User, User.id == Session.mentor_id)
                .where(Session.id == session_id, scope)
                .with_for_update(of=Session)
            )
        )
        .mappings()
        .one_or_none()
    )


def _refuse_out_of_turn(
    row: RowMapping, action: str, role: SessionParty, *, now: dt.datetime, verb: str
) -> None:
    """Raise :class:`ConflictError` when ``action`` may not be taken now: the
    wrong state, a request past its deadline for the mentor, or inside the
    cancellation cutoff. ``verb`` is how the refusal names what was refused."""
    rule = TRANSITIONS[action]
    if SessionStatus(row["status"]) not in rule.allowed_from:
        raise ConflictError(f"a {row['status']} session cannot be {verb}")
    if role is SessionParty.MENTOR and row["lapsed"]:
        # Past `respond_by` the request is expired in all but the stored word,
        # which the deadline callback writes seconds later (decision 245, the
        # hourly sweep as backstop); answering it now would confirm an hour the
        # mentee was told had lapsed.
        raise ConflictError(f"this request passed its answer deadline and cannot be {verb}")
    if rule.honours_cutoff and too_late_to_cancel(row["starts_at"], now):
        minutes = int(CANCELLATION_CUTOFF.total_seconds() // 60)
        raise ConflictError(f"a session cannot be {verb} within {minutes} minutes of its start")


async def _end(
    session: AsyncSession,
    session_id: UUID,
    row: RowMapping,
    *,
    actor_id: UUID,
    role: SessionParty,
    action: str,
    reason_code: SessionReasonCode | str | None,
    reason_text: str | None,
    release_slot: bool,
    now: dt.datetime,
    refunds: RefundPolicy,
    notify: bool,
    moved: bool = False,
) -> None:
    """**What every transition does once it is allowed**: the status, the
    mentor's kept hour, the event, the refund and the message. Shared by the
    four endpoints, which check first in :func:`transition`, and by account
    deletion, which ends each open session for a reason no party may give.
    ``row`` is the session as :func:`transition` reads it. ``moved`` is a move's
    ending (decision 300): no refund, and no analytics event, since the session
    carries on at its new time. Does not commit."""
    rule = TRANSITIONS[action]
    await session.execute(update(Session).where(Session.id == session_id).values(status=rule.to))

    # **The hour goes back on the grid by default**, because `cancelled` is in
    # `FREES_THE_HOUR`. A mentor who says they are not free records that as an
    # availability exception instead — the mechanism that already means it,
    # which they can see and remove. Session state is not where unavailability
    # lives; that reading is what kept a cancelled hour hidden and unbookable
    # with nothing able to release it.
    if records_unavailability(action, role, release_slot=release_slot):
        await block_session_window(
            session,
            row["mentor_id"],
            starts_at=row["starts_at"],
            duration_minutes=row["duration_minutes"],
            timezone=row["timezone"],
            reason=BLOCKED_BY_CANCELLATION,
        )
    event_id = await session.scalar(
        insert(SessionEvent)
        .values(
            session_id=session_id,
            from_status=row["status"],
            to_status=rule.to,
            actor_id=actor_id,
            actor_type=ActorType.USER,
            reason_code=reason_code,
            reason_text=reason_text,
        )
        .returning(SessionEvent.id)
    )
    if not moved:
        await _report(session, session_id, row, rule.to, event_id, reason_code, now=now)

    # **Whether the mentee's credit comes back is `domain.refunds`'s call**
    # (decision 229): a request that never became a session always refunds; a
    # mentor's cancellation always refunds; a mentee's only with the
    # deployment's notice (`refunds`, twelve hours unless configured). Asked here
    # and written here, so the status and the refund commit together — a
    # session marked cancelled with the credit still owed is the state a retry
    # cannot fix, because the transition already happened.
    owed = transition_refund(
        rule.to, actor=role, starts_at=row["starts_at"], now=now, policy=refunds
    )
    # A move carries the credit to the new session instead (decision 300).
    if not moved and owed is not None:
        await refund_credit(session, row["mentee_id"], session_id, reason=owed, now=now)

    # **The party who did not act.** `cancel` is the only action either of them
    # may take, which is why `recipients` needs the actor at all — for the other
    # three the answer follows from the action.
    if not notify:
        return
    told = TRANSITION_NOTICE[action]
    await enqueue(
        session,
        told,
        entity_type="session",
        entity_id=session_id,
        recipient_ids=recipients(
            told,
            mentor_id=row["mentor_id"],
            mentee_id=row["mentee_id"],
            actor_id=actor_id,
        ),
        # What the event says, kept on the row: the code is worded and the side
        # is named only at send time (`domain/messages.py`), so a party who has
        # since deleted their account is not named (#288).
        variables={
            "reason_text": reason_text or "",
            "reason_code": str(reason_code or ""),
            "cancel_initiator": str(role),
        },
    )


async def mentor_to_move_with(
    session: AsyncSession, session_id: UUID, mentee_id: UUID
) -> UUID | None:
    """The mentor of this mentee's own session; ``None`` to anybody else."""
    mentor_id: UUID | None = await session.scalar(
        select(Session.mentor_id).where(Session.id == session_id, Session.mentee_id == mentee_id)
    )
    return mentor_id


async def end_for_move(
    session: AsyncSession,
    session_id: UUID,
    mentee_id: UUID,
    *,
    now: dt.datetime,
    refunds: RefundPolicy,
    reason_text: str | None = None,
) -> RowMapping:
    """End the mentee's session being moved, and return it as it was (decision 300).
    ``reason_text`` is the mentee's note about the move, kept on the event.

    The ending the mentee would choose themselves, read off :data:`TRANSITIONS`
    and checked as :func:`transition` checks it: a confirmed session is
    cancelled, a request still waiting is withdrawn. **Only while that ending
    would refund the credit**, which a withdrawal always does and a cancellation
    does with the deployment's notice: the credit carries to the new session, so
    a move must never turn a forfeited credit into a refundable one. Inside the
    window it is :class:`MoveTooLateError`; cancelling is still open.

    Coded `rescheduled`, with no refund and no message: the credit and the news
    go to the new session, which the caller books in this same transaction. The
    mentor's hour is freed as on a mentee cancel.

    **The parties are key-share locked before the session row**, the order
    account deletion's `FOR UPDATE` on the account meets, so the two queue
    rather than deadlock. Scoped to the mentee in the query: anyone else, the
    mentor included, finds no session. Does not commit.
    """
    mine = Session.mentee_id == mentee_id
    mentor_id = await mentor_to_move_with(session, session_id, mentee_id)
    if mentor_id is None:
        raise NotFoundError(NO_SUCH_SESSION)
    await session.execute(
        select(User.id)
        .where(User.id.in_((mentor_id, mentee_id)))
        .order_by(User.id)
        .with_for_update(read=True, key_share=True)
    )
    row = await _locked_session(session, session_id, mine, now=now)
    if row is None:  # pragma: no cover - read above, and sessions are never deleted
        raise NotFoundError(NO_SUCH_SESSION)
    try:
        action = ending_for(SessionStatus(row["status"]), SessionParty.MENTEE)
    except LookupError:
        raise ConflictError(f"a {row['status']} session cannot be moved") from None
    # `transition`'s other checks cannot refuse here: `ending_for` already
    # picked an action allowed from this status, the deadline binds only the
    # mentor, and the refund window below (at least an hour, by configuration)
    # always covers the ten-minute cutoff.
    if row["session_type_id"] is None:
        # A migrated session names no offering, so there is no grid to move on.
        raise ConflictError("this session has no session type to move within; book a new time")
    if (
        transition_refund(
            TRANSITIONS[action].to,
            actor=SessionParty.MENTEE,
            starts_at=row["starts_at"],
            now=now,
            policy=refunds,
        )
        is None
    ):
        hours = int(refunds.mentee_cancel_notice.total_seconds() // 3600)
        raise MoveTooLateError(
            f"a session cannot be moved within {hours} hours of its start; cancel it instead"
        )
    await _end(
        session,
        session_id,
        row,
        actor_id=mentee_id,
        role=SessionParty.MENTEE,
        action=action,
        reason_code=SessionReasonCode.RESCHEDULED,
        reason_text=reason_text,
        release_slot=True,
        now=now,
        refunds=refunds,
        notify=False,
        moved=True,
    )
    return row


async def queue_session_confirmed(
    session: AsyncSession,
    mentee_id: UUID,
    session_id: UUID,
    entry_point: object,
    *,
    now: dt.datetime,
) -> None:
    """`session_confirmed` about its mentee (PRD 30): the one place it is
    written, for a booking confirmed outright and a request accepted."""
    await enqueue_analytics(
        session,
        AnalyticsEvent.SESSION_CONFIRMED,
        mentee_id,
        session_properties(session_id, entry_point),
        at=now,
    )


async def _report(
    session: AsyncSession,
    session_id: UUID,
    row: RowMapping,
    to: SessionStatus,
    event_id: Any,
    reason_code: SessionReasonCode | str | None,
    *,
    now: dt.datetime,
) -> None:
    """The analytics event for a session confirmed or cancelled, about its
    mentee (PRD 30). Who cancelled is `session_stats.canceller` read off the
    event just written, the one rule the dashboard and the session read use."""
    if to is SessionStatus.CONFIRMED:
        await queue_session_confirmed(
            session, row["mentee_id"], session_id, row["entry_point"], now=now
        )
    elif to is SessionStatus.CANCELLED:
        by = await session.scalar(
            select(canceller(SessionEvent.actor_id, SessionEvent.actor_type))
            .join(Session, Session.id == SessionEvent.session_id)
            .where(SessionEvent.id == event_id)
        )
        await enqueue_analytics(
            session,
            AnalyticsEvent.SESSION_CANCELLED,
            row["mentee_id"],
            cancelled_properties(session_id, by, reason_code, row["entry_point"]),
            at=now,
        )


def _past(action: str) -> str:
    """`cancel` -> `cancelled`, for the refusal message.

    The stored status is the word a client already knows, so the message uses it
    rather than the verb — and it comes from the transition table rather than
    from string surgery, which would have to know that `cancel` doubles its `l`.
    """
    return str(TRANSITIONS[action].to)


async def expire_requests(
    session: AsyncSession,
    *,
    now: dt.datetime,
    calendar: CalendarPort | None = None,
    session_ids: Sequence[UUID] | None = None,
) -> int:
    """Kill every unanswered request past its deadline. Returns the count.

    **This is what stops an abandoned request holding a mentor's hour forever.**
    `sessions_no_mentor_double_booking` covers `LIVE_STATUSES`, which includes
    `pending_mentor_approval`, and `slot_store._busy` counts it too — so until
    something writes a terminal status the slot is gone. `expired` is in
    `FREES_THE_HOUR`, so the moment this runs the hour comes back on both.

    **The status is `expired`, which the UI shows as "Unconfirmed".** The label
    differs from the stored value deliberately: nothing was declined and nobody
    withdrew, and calling it either would attribute a decision to a person who
    never made one.

    **Idempotent**, like the attendance sweep beside it and for the same reason:
    only `pending_mentor_approval` rows are touched, so a second run finds
    nothing and writes no second event. The two sweeps act on disjoint statuses,
    so their order in a run does not matter.

    ``session_ids`` narrows it to those requests: the callback booking schedules
    for one request's deadline expires that one through this same code, so a
    request expired at its deadline and one expired by the sweep are the same
    thing (owner, 2026-10-13).

    Does not commit.
    """
    narrowed = [Session.id.in_(session_ids)] if session_ids is not None else []
    expired = (
        (
            await session.execute(
                update(Session)
                .where(*lapsed_request(now), *narrowed)
                .values(status=SessionStatus.EXPIRED)
                .returning(Session.id, Session.mentor_id, Session.mentee_id)
            )
        )
        .mappings()
        .all()
    )
    if not expired:
        return 0

    # `actor_id` null with `actor_type` system: nobody decided this, and the
    # model's own docstring calls that honest for a sweep and better than
    # inventing a system user. The reason code is the one value in
    # `SessionReasonCode` that only a sweep can produce, which is why no party
    # is permitted to send it.
    await session.execute(
        insert(SessionEvent),
        [
            {
                "session_id": row["id"],
                "from_status": SessionStatus.PENDING_MENTOR_APPROVAL,
                "to_status": SessionStatus.EXPIRED,
                "actor_id": None,
                "actor_type": ActorType.SYSTEM,
                "reason_code": SessionReasonCode.EXPIRED_NO_RESPONSE,
            }
            for row in expired
        ],
    )

    # **The same refund, for the request nobody answered.** `refund_credit` is
    # once-per-session at the database, so this sweep re-running — which it does
    # every hour, and which its own docstring calls idempotent — pays each
    # request back exactly once. The reason comes from the same rule the
    # transitions ask, so "an expired request refunds" is written once.
    owed = never_agreed_refund(SessionStatus.EXPIRED)
    for row in expired:
        if owed is not None:
            await refund_credit(session, row["mentee_id"], row["id"], reason=owed, now=now)

    # **Both parties, and this is the rule's one exception.** Nobody acted, so
    # neither of them already knows — the mentor let it lapse and the mentee has
    # been waiting on an answer that is no longer coming.
    for row in expired:
        await enqueue(
            session,
            Notification.REQUEST_EXPIRED,
            entity_type="session",
            entity_id=row["id"],
            recipient_ids=recipients(
                Notification.REQUEST_EXPIRED,
                mentor_id=row["mentor_id"],
                mentee_id=row["mentee_id"],
            ),
        )

    # **An expired request ends a session too, so its event goes with it.**
    # The calendar is optional only for tests; the runner always passes one. A
    # caller passing none leaves the ids in place for `retry_releases` (#423).
    #
    # `expired` is a sequence of row mappings, not of ids — it is built with
    # `.mappings()` and the notification block above reads `row["id"]` from it.
    # This loop was written against a branch where it was ids, and taking it
    # verbatim would hand `release_meeting` a mapping where it wants a `UUID`.
    if calendar is not None:
        for row in expired:
            await on_ended(session, row["id"], calendar=calendar)
    return len(expired)


async def end_for_deleted_account(
    session: AsyncSession,
    user_id: UUID,
    *,
    now: dt.datetime,
    refunds: RefundPolicy,
) -> list[UUID]:
    """End every open session of an account being deleted, and return the ids
    whose calendar event the caller releases **after it commits**: one Google
    call per session does not belong inside a transaction holding these locks,
    and the hourly `retry_releases` backstops a release that never runs.

    **Open is what the deletion modal counts**: a confirmed session that has not
    started, or a request the mentor can still answer (`pending_requests`). Each
    ends by the action :func:`ending_for` gives that side, through :func:`_end`
    with `account_deleted`, so the other party gets the usual message and refund.

    **A request already past its deadline is expired now**, by the sweep's own
    code, rather than left for the sweep: its refund would otherwise land after
    the account's credits were expired, a live lot on a deleted account.

    **Not the cancellation cutoff**: it stops a party changing their mind at the
    last minute, and a deleted account will not turn up, so the other person is
    better told now. A session already under way is left to the attendance sweep.

    Locked in id order, like every sweep, so two writers cannot deadlock.
    Does not commit.
    """
    mine = is_a_party(user_id)
    lapsed = list(
        (
            await session.execute(
                select(Session.id)
                .where(mine, *lapsed_request(now))
                .order_by(Session.id)
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if lapsed:
        await expire_requests(session, now=now, session_ids=lapsed)
    rows = (
        (
            await session.execute(
                select(
                    Session.id,
                    Session.status,
                    Session.starts_at,
                    Session.mentor_id,
                    Session.mentee_id,
                    Session.duration_minutes,
                    Session.entry_point,
                    User.timezone,
                )
                .join(User, User.id == Session.mentor_id)
                .where(mine, or_(and_(*upcoming_session(now)), and_(*awaiting_mentor(now))))
                .order_by(Session.id)
                .with_for_update(of=Session)
            )
        )
        .mappings()
        .all()
    )
    for row in rows:
        role = role_of(mentor_id=row["mentor_id"], actor_id=user_id)
        await _end(
            session,
            row["id"],
            row,
            actor_id=user_id,
            role=role,
            action=ending_for(SessionStatus(row["status"]), role),
            reason_code=SessionReasonCode.ACCOUNT_DELETED,
            reason_text=None,
            release_slot=True,
            now=now,
            refunds=refunds,
            notify=True,
        )
    return [*lapsed, *(row["id"] for row in rows)]
