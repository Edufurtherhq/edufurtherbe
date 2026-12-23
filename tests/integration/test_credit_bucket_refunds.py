"""A refunded credit goes back to the part of the card it came from (decision 232).

Through the real booking and decline, so the ledger link the split follows is
the one `spend_credit` and `refund_credit` actually write.
"""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.helpers.api_booking import a_bookable_offering, a_mentee
from tests.integration.helpers.api_credit_refunds import mentor_token

from app.core.config import Settings
from app.domain.credits import credit_ladder, end_of_month
from app.infra.db.credit_store import CreditSummary, get_credit_summary
from app.infra.db.engine import create_session_factory
from conftest import A_REASON, add_lot

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

LADDER = credit_ladder(Settings(_env_file=None))
SESSIONS = "/api/v1/sessions"
MONTH_END = dt.datetime(2099, 1, 1, tzinfo=dt.UTC)
#: Where a refund of a perishable lot lands: this month's end (`refund_expiry`).
THIS_MONTH_END = end_of_month(dt.datetime.now(dt.UTC))
#: Two expiries before `THIS_MONTH_END`, in order, wherever in the month this runs.
_LEFT = THIS_MONTH_END - dt.datetime.now(dt.UTC)
FIRST = THIS_MONTH_END - _LEFT * 2 / 3
SECOND = THIS_MONTH_END - _LEFT / 3


async def paid_from(
    engine: AsyncEngine, mentee: UUID, source: str, expires: dt.datetime | None
) -> None:
    """Give an unfunded mentee one credit, of ``source``."""
    async with engine.begin() as conn:
        await add_lot(conn, mentee, source=source, granted=1, expires_at=expires)


async def book_then_decline(
    engine: AsyncEngine,
    client: httpx.AsyncClient,
    tag: str,
    source: str,
    expires: dt.datetime | None,
) -> UUID:
    mentor, session_type = await a_bookable_offering(engine, tag)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET requires_booking_confirmation = true WHERE user_id = :u"
            ),
            {"u": mentor},
        )
    mentee, token = await a_mentee(engine, tag, funded=False)
    await paid_from(engine, mentee, source, expires)

    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots", params={"session_type_id": str(session_type)}
    )
    booked = await client.post(
        SESSIONS,
        json={"session_type_id": str(session_type), "starts_at": slots.json()["data"][-1]["start"]},
        headers=token | {"Idempotency-Key": str(uuid4())},
    )
    assert booked.status_code == 201, booked.text
    declined = await client.post(
        f"{SESSIONS}/{booked.json()['id']}/decline",
        json=A_REASON,
        headers=await mentor_token(engine, mentor),
    )
    assert declined.status_code == 200, declined.text
    return mentee


async def summary(engine: AsyncEngine, user_id: UUID) -> CreditSummary:
    async with create_session_factory(engine)() as db:
        return await get_credit_summary(db, user_id, ladder=LADDER)


async def test_a_refunded_monthly_credit_comes_back_as_monthly(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    mentee = await book_then_decline(db_engine, api_client, "bk-monthly", "monthly_free", MONTH_END)

    result = await summary(db_engine, mentee)

    assert result.balance == 1
    assert (result.monthly.balance, result.bonus.balance) == (1, 0)


async def test_a_refunded_support_credit_comes_back_as_bonus(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """Only a support grant is bonus since decision 308; its refund goes back
    there, dying at this month's end like every refund of a perishable lot."""
    mentee = await book_then_decline(db_engine, api_client, "bk-support", "admin_grant", MONTH_END)

    result = await summary(db_engine, mentee)

    assert result.balance == 1
    assert (result.monthly.balance, result.bonus.balance) == (0, 1)
    assert [(g.count, g.expires_at) for g in result.bonus.groups] == [(1, THIS_MONTH_END)]


async def test_two_refunds_each_go_back_to_their_own_part(
    db_engine: AsyncEngine, api_client: httpx.AsyncClient
) -> None:
    """One mentee, one refund from each part, beside another mentee's booking.

    Two mentors, because a mentee may hold only one live session per mentor.
    The other mentee's bookings put foreign rows in the ledger. The
    `debit.user_id` scope on the refund-origin join is defence in depth that no
    test can isolate: `fk_credit_transactions_session_belongs_to_user` already
    refuses a ledger row whose user is not that session's mentee, so another
    user's debit on the same session cannot be written.
    """
    mentee, token = await a_mentee(db_engine, "bk-both", funded=False)
    async with db_engine.begin() as conn:
        await add_lot(conn, mentee, source="monthly_free", granted=1, expires_at=FIRST)
        await add_lot(conn, mentee, source="admin_grant", granted=1, expires_at=SECOND)
    _, other_token = await a_mentee(db_engine, "bk-both-other")

    # Spending takes the soonest expiry. The monthly credit (FIRST) pays the
    # first booking; its refund dies at this month's end, after the support
    # grant (SECOND), so the support grant pays the second — and each refund
    # goes back to its own part. Both expire before the month does, which is
    # what makes the second booking reach the support grant rather than the
    # first refund.
    # Each request a different hour from the rest: the other mentee's two stay
    # live, and a mentee may not hold overlapping sessions.
    for index, tag in ((-1, "bk-both-a"), (-3, "bk-both-b")):
        session_id, mentor = await request_one(db_engine, api_client, tag, token, slot=index)
        await request_one(db_engine, api_client, f"{tag}-x", other_token, slot=index - 1)
        declined = await api_client.post(
            f"{SESSIONS}/{session_id}/decline",
            json=A_REASON,
            headers=await mentor_token(db_engine, mentor),
        )
        assert declined.status_code == 200, declined.text

    result = await summary(db_engine, mentee)

    assert result.balance == 2
    assert (result.monthly.balance, result.bonus.balance) == (1, 1)
    assert [(g.count, g.expires_at) for g in result.bonus.groups] == [(1, THIS_MONTH_END)]


async def request_one(
    engine: AsyncEngine, client: httpx.AsyncClient, tag: str, token: dict[str, str], *, slot: int
) -> tuple[str, UUID]:
    """A request on a fresh mentor that confirms by hand."""
    mentor, session_type = await a_bookable_offering(engine, tag)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE mentor_profiles SET requires_booking_confirmation = true WHERE user_id = :u"
            ),
            {"u": mentor},
        )
    slots = await client.get(
        f"/api/v1/users/{mentor}/availability/slots", params={"session_type_id": str(session_type)}
    )
    booked = await client.post(
        SESSIONS,
        json={
            "session_type_id": str(session_type),
            "starts_at": slots.json()["data"][slot]["start"],
        },
        headers=token | {"Idempotency-Key": str(uuid4())},
    )
    assert booked.status_code == 201, booked.text
    return booked.json()["id"], mentor
