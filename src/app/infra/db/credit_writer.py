"""Granting, spending and refunding credits. Every lot is created here.

The level grants (``credit_grants``, decision 308), admin grants and refunds
each write **two rows**: the lot, and the ledger entry saying it appeared. Each
call site remembering to write the second is the duplication non-negotiable #8
names, and the failure mode is the quiet one: a balance that moved with nothing
recording why, which is precisely what D8 chose a ledger over a counter to
prevent. So the pairing lives in :func:`grant`, once.

NO FUNCTION HERE COMMITS
========================
The caller does. A grant is almost never alone in its transaction — onboarding
completes *and* grants, an invite qualifies *and* grants — and a commit here
would split those into two, leaving a state where the producer fired and the
credit did not exist. The dependency that calls this is where the commit sits,
which is this project's settled shape for writes.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import insert, nulls_last, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InsufficientCreditError
from app.domain.analytics_events import AnalyticsEvent, granted_properties, spent_properties
from app.domain.credits import expiry_for, refund_expiry
from app.domain.enums import CreditReason, CreditSource
from app.infra.db.credit_store import paying_sessions, spendable_now
from app.infra.db.locks import LockNamespace, xact_lock
from app.infra.db.models.credits import _REFUND_PREDICATE, CreditLot, CreditTransaction
from app.infra.db.outbox import enqueue_analytics, enqueue_analytics_each

__all__ = ["grant", "grant_many", "refund_credit", "spend_credit"]


async def grant_many(
    session: AsyncSession,
    quantities: Mapping[UUID, int],
    *,
    source: CreditSource,
    now: dt.datetime,
) -> dict[UUID, UUID]:
    """Create one lot of ``source`` per user, each with the ledger entry that
    says it appeared. Returns each user's new lot id.

    **Two statements however many users**: the 1st's grant pays every mentee
    while holding their row locks, so a round trip per user would hold them
    for thousands of trips (found by code review).

    Expiry is not a parameter, deliberately: it comes from
    :func:`app.domain.credits.expiry_for`, so the producers cannot drift on
    when a credit dies. ``REFUND`` is refused there rather than answered, since a
    refund inherits from the lot it replaces — :func:`refund_credit` is its path.

    The ledger entry — positive delta, reason ``grant`` — is written for every
    lot without exception: a balance that rose with no row saying why is the
    state the ledger exists to make impossible.
    """
    if not quantities:
        return {}
    expires_at = expiry_for(source, now=now)

    created = (
        await session.execute(
            insert(CreditLot).returning(CreditLot.id, CreditLot.user_id),
            [
                {
                    "user_id": user_id,
                    "source": source,
                    "quantity_granted": quantity,
                    "quantity_remaining": quantity,
                    "expires_at": expires_at,
                }
                for user_id, quantity in quantities.items()
            ],
        )
    ).all()
    lots = {UUID(str(user_id)): UUID(str(lot_id)) for lot_id, user_id in created}

    await session.execute(
        insert(CreditTransaction),
        [
            {
                "user_id": user_id,
                "credit_lot_id": lot_id,
                "delta": quantities[user_id],
                "reason": CreditReason.GRANT,
                "session_id": None,
            }
            for user_id, lot_id in lots.items()
        ],
    )
    await enqueue_analytics_each(
        session,
        AnalyticsEvent.CREDIT_GRANTED,
        [(user_id, granted_properties(quantities[user_id], source)) for user_id in lots],
        at=now,
    )
    return lots


async def grant(
    session: AsyncSession,
    user_id: UUID,
    *,
    source: CreditSource,
    quantity: int,
    now: dt.datetime,
) -> UUID:
    """Create a lot of ``source`` for one user and record it. Returns the lot
    id. :func:`grant_many` for one, so the pairing is written once."""
    return (await grant_many(session, {user_id: quantity}, source=source, now=now))[user_id]


async def spend_credit(
    session: AsyncSession, user_id: UUID, session_id: UUID, *, now: dt.datetime
) -> UUID:
    """Take one credit for a booking. Returns the lot it came from.

    Raises :class:`InsufficientCreditError` when there is nothing spendable.
    Does not commit — the caller owns the transaction, and here that caller is
    the one writing the session, which is the whole point: a session that exists
    without its debit is a free booking, and a debit without its session is a
    credit taken for nothing.

    **The advisory lock is taken before the balance is read, and that ordering
    is the entire guarantee.** Reading then writing is a check-time-of-use race:
    two bookings arriving together both see a balance of one, both pass the
    check, and both insert. ``pg_advisory_xact_lock`` is held until the
    transaction ends, so the second booking blocks until the first has committed
    its debit and then reads the balance the first one left behind.

    **A wrong lock is invisible** — it does not error, it simply fails to
    protect — which is why the test for this runs two genuinely concurrent
    bookings and asserts the *rows*, rather than asserting that the lock was
    called.

    ``quantity_remaining >= 0`` is the second wall. If the lock were ever wrong,
    the database refuses the negative rather than letting a balance go under.

    **Which lot pays: soonest-expiring first, never-expiring last.** Burning a
    perishable credit before a permanent one is what a user would choose if
    asked, and it minimises the balance that quietly dies at the reset. Once
    payments land it also means free credits are spent before purchased ones,
    which is the difference between a refund conversation and a chargeback.
    ``NULLS LAST`` is PostgreSQL's default for ``ASC`` and is written anyway,
    because the whole ordering turns on it.
    """
    await xact_lock(session, LockNamespace.CREDIT, str(user_id))

    lot_id = await session.scalar(
        select(CreditLot.id)
        .where(
            CreditLot.user_id == user_id,
            CreditLot.quantity_remaining > 0,
            # The one copy of this rule — see `credit_store.spendable_now`.
            spendable_now(now),
        )
        # Soonest-expiring first, never-expiring last. `nulls_last` is
        # PostgreSQL's default for ASC and is written anyway, because the whole
        # ordering turns on it.
        .order_by(nulls_last(CreditLot.expires_at.asc()), CreditLot.created_at.asc())
        .limit(1)
    )

    if lot_id is None:
        raise InsufficientCreditError("you have no credits left")

    # **Guarded, and the rowcount is checked.** Unguarded, a lot that reached
    # zero between the select and here violates `quantity_remaining >= 0` — and
    # a CHECK violation aborts the transaction, so the caller gets a 500 on a
    # dead transaction rather than the 409 that says "you are out of credits".
    #
    # The advisory lock above should make that unreachable. This is what happens
    # when it is not: the same refusal, by the same name, rather than a 500 that
    # tells the client nothing it can act on. A test asserting only "the balance
    # never went negative" passes on the 500, which is why that is not the
    # assertion made of it.
    spent = await session.scalar(
        text(
            "UPDATE credit_lots SET quantity_remaining = quantity_remaining - 1 "
            "WHERE id = :lot AND quantity_remaining > 0 "
            "RETURNING id"
        ),
        {"lot": lot_id},
    )
    if spent is None:
        raise InsufficientCreditError("you have no credits left")

    await session.execute(
        insert(CreditTransaction).values(
            user_id=user_id,
            credit_lot_id=lot_id,
            delta=-1,
            reason=CreditReason.SESSION_BOOKED,
            session_id=session_id,
        )
    )
    await enqueue_analytics(
        session,
        AnalyticsEvent.CREDIT_SPENT,
        user_id,
        spent_properties(1, session_id),
        at=now,
    )

    return UUID(str(lot_id))


async def refund_credit(
    session: AsyncSession,
    user_id: UUID,
    session_id: UUID,
    *,
    reason: CreditReason,
    now: dt.datetime,
) -> UUID | None:
    """Hand a credit back for a session that will not happen. Does not commit.

    Returns the new lot, or ``None`` when this session was already refunded.

    **A fresh lot, not a return to the original** (decision 11). The original
    may already be dead — an expiry sweep on 2 September refunds a request made
    in August — and returning a credit to a dead lot refunds nothing. Its
    *semantics* carry over, never its date: never-expiring in, never-expiring
    out, otherwise end of the current month (decision 12).

    **Once per session, and the database says so.** `uq_credit_transactions_one_
    refund_per_session` is partial on the refund reasons, so a second refund for
    the same session is refused rather than paid — which matters because the
    expiry sweep is scheduled and re-runs, and because a mentor could decline a
    request the sweep has already expired. `ON CONFLICT DO NOTHING` reports that
    as `None` rather than raising, since a second attempt is an ordinary
    outcome here rather than an error.

    The original lot is found through the debit that paid for this session, or,
    for a moved session, for the one it was moved from (decision 300): a move
    carries the credit rather than refunding and charging again, so the debit
    names the first session of the chain. If there is no debit — a session
    booked before credits existed, or one an admin created — there is nothing
    to refund and this is a no-op.
    """
    payers = paying_sessions(user_id)
    original = (
        await session.execute(
            select(CreditLot.expires_at)
            .join(CreditTransaction, CreditTransaction.credit_lot_id == CreditLot.id)
            .join(payers, payers.c.payer_id == CreditTransaction.session_id)
            .where(
                payers.c.session_id == session_id,
                CreditTransaction.reason == CreditReason.SESSION_BOOKED,
            )
            .limit(1)
        )
    ).one_or_none()

    if original is None:
        return None

    lot_id = (
        await session.execute(
            pg_insert(CreditLot)
            .values(
                user_id=user_id,
                source=CreditSource.REFUND,
                quantity_granted=1,
                quantity_remaining=1,
                expires_at=refund_expiry(original.expires_at, now=now),
            )
            .returning(CreditLot.id)
        )
    ).scalar_one()

    recorded = (
        await session.execute(
            pg_insert(CreditTransaction)
            .values(
                user_id=user_id,
                credit_lot_id=lot_id,
                delta=1,
                reason=reason,
                session_id=session_id,
            )
            .on_conflict_do_nothing(
                index_elements=["session_id"],
                index_where=text(_REFUND_PREDICATE),
            )
            .returning(CreditTransaction.id)
        )
    ).scalar_one_or_none()

    if recorded is None:
        # The ledger refused, so the lot must go too — otherwise the balance
        # rises with nothing saying why, which is the state D8 chose a ledger
        # over a counter to prevent.
        await session.execute(text("DELETE FROM credit_lots WHERE id = :lot"), {"lot": lot_id})
        return None

    return UUID(str(lot_id))
