"""The shared credit fixtures leave the ledger the real writers leave.

A lot with no ledger row is a balance that rose with nothing saying why, the
state D8 chose a ledger over a counter to prevent. Every helper that writes a
lot is held to the identity a reconciliation checks: the lot's ledger sums to
what it has left, and its first row grants exactly what it was granted.
"""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_sessions import make_session

from conftest import add_lot, add_user, fund, fund_by_auth

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


async def a_mentee(engine: AsyncEngine, auth_id: UUID | None = None) -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            f"{uuid4()}@example.com",
            auth_id=auth_id,
            primary_role="mentee",
            timezone="Africa/Lagos",
        )


async def lots_of(engine: AsyncEngine, user_id: UUID) -> list[tuple[int, int, int, int]]:
    """Per lot: granted, remaining, the ledger's sum, and its grant row's delta."""
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT l.quantity_granted, l.quantity_remaining, "
                "COALESCE(SUM(t.delta), 0), "
                "COALESCE(MAX(t.delta) FILTER (WHERE t.delta > 0), 0) "
                "FROM credit_lots l LEFT JOIN credit_transactions t ON t.credit_lot_id = l.id "
                "WHERE l.user_id = :u GROUP BY l.id"
            ),
            {"u": user_id},
        )
        return [(r[0], r[1], r[2], r[3]) for r in rows]


async def test_fund_writes_the_lot_and_its_grant(db_engine: AsyncEngine) -> None:
    user_id = await a_mentee(db_engine)
    async with db_engine.begin() as conn:
        await fund(conn, user_id, 5)

    assert await lots_of(db_engine, user_id) == [(5, 5, 5, 5)]


async def test_fund_by_auth_writes_the_lot_and_its_grant(db_engine: AsyncEngine) -> None:
    auth_id = uuid4()
    user_id = await a_mentee(db_engine, auth_id)
    async with db_engine.begin() as conn:
        await fund_by_auth(conn, auth_id, 5)

    assert await lots_of(db_engine, user_id) == [(5, 5, 5, 5)]


async def test_a_part_spent_lot_carries_the_debit_that_spent_it(db_engine: AsyncEngine) -> None:
    user_id = await a_mentee(db_engine)
    async with db_engine.begin() as conn:
        await add_lot(conn, user_id, source="monthly_free", granted=3, remaining=1)
        await add_lot(conn, user_id, source="admin_grant", granted=2, remaining=0)

    assert sorted(await lots_of(db_engine, user_id)) == [(2, 0, 0, 2), (3, 1, 1, 3)]


async def ledger_of(engine: AsyncEngine, user_id: UUID) -> list[tuple[int, str, dt.datetime]]:
    async with engine.connect() as conn:
        rows = await conn.execute(
            text(
                "SELECT delta, reason, created_at FROM credit_transactions "
                "WHERE user_id = :u ORDER BY created_at, id"
            ),
            {"u": user_id},
        )
        return [(r[0], r[1], r[2]) for r in rows]


async def test_the_debit_is_written_after_the_grant_by_default(db_engine: AsyncEngine) -> None:
    """Default times, one transaction: the grant at `now()` and the debit at
    `clock_timestamp()`. Both at `now()` would share a `created_at` and sort
    by `id`, which is random within a millisecond."""
    user_id = await a_mentee(db_engine)
    async with db_engine.begin() as conn:
        await add_lot(conn, user_id, source="monthly_free", granted=3, remaining=1)

    ledger = await ledger_of(db_engine, user_id)

    assert [(delta, reason) for delta, reason, _ in ledger] == [(3, "grant"), (-2, "lot_expired")]
    assert ledger[0][2] < ledger[1][2]


async def test_a_debit_follows_a_given_grant_time(db_engine: AsyncEngine) -> None:
    user_id = await a_mentee(db_engine)
    at = dt.datetime(2026, 8, 1, 9, 0, tzinfo=dt.UTC)
    async with db_engine.begin() as conn:
        await add_lot(conn, user_id, source="monthly_free", granted=3, remaining=1, granted_at=at)

    (_, _, granted), (_, _, spent) = await ledger_of(db_engine, user_id)

    assert granted == at
    assert spent > granted


async def test_a_lot_spent_on_a_session_carries_one_booking_per_credit(
    db_engine: AsyncEngine,
) -> None:
    user_id = await a_mentee(db_engine)
    mentor = await a_mentee(db_engine)
    async with db_engine.begin() as conn:
        await conn.execute(
            text("INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'M')"),
            {"u": mentor},
        )
    session_id = await make_session(db_engine, mentor, user_id)
    async with db_engine.begin() as conn:
        await add_lot(
            conn, user_id, source="monthly_free", granted=3, remaining=1, spent_on=session_id
        )

    assert [(d, r) for d, r, _ in await ledger_of(db_engine, user_id)] == [
        (3, "grant"),
        (-1, "session_booked"),
        (-1, "session_booked"),
    ]
    assert await lots_of(db_engine, user_id) == [(3, 1, 1, 3)]


async def test_a_spend_time_without_a_grant_time_is_refused() -> None:
    """Without a grant time the grant is at transaction time, which a fixed
    spend time could precede."""
    with pytest.raises(ValueError, match="granted_at"):
        await add_lot(None, uuid4(), granted=3, remaining=1, spent_at=dt.datetime.now(dt.UTC))


async def test_a_spend_time_before_the_grant_is_refused() -> None:
    at = dt.datetime(2026, 8, 1, tzinfo=dt.UTC)
    with pytest.raises(ValueError, match="granted_at"):
        await add_lot(None, uuid4(), granted=3, remaining=1, granted_at=at, spent_at=at)


async def test_a_session_with_nothing_spent_is_refused() -> None:
    with pytest.raises(ValueError, match="spends nothing"):
        await add_lot(None, uuid4(), granted=3, spent_on=uuid4())
