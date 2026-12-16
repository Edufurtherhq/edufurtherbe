"""The marketing choice store's own contract (decision 382), apart from the
webhook that calls it: a failed send leaves no record behind, whatever the
caller does with the session next."""

from __future__ import annotations

import datetime as dt

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker
from tests.emailit_fakes import FakeAudiences

from app.domain.enums import MarketingChoice
from app.domain.marketing_consent import Choice
from app.infra.clients.emailit import EmailitError
from app.infra.db.marketing_choices import apply_choices, record_if_latest

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

AT = dt.datetime(2026, 12, 16, 10, tzinfo=dt.UTC)


async def recorded(engine: AsyncEngine) -> int:
    async with engine.connect() as conn:
        return int(
            (await conn.execute(text("SELECT count(*) FROM marketing_choices"))).scalar_one()
        )


async def test_a_failed_send_rolls_its_record_back(db_engine: AsyncEngine) -> None:
    """Even when the caller commits afterwards, the retry must find it news."""
    choice = Choice("ada@example.test", MarketingChoice.RESUBSCRIBED, AT)
    async with async_sessionmaker(db_engine)() as session:
        with pytest.raises(EmailitError):
            await apply_choices(session, FakeAudiences(fail_all=True), [choice], now=AT)
        await session.commit()

    assert await recorded(db_engine) == 0


async def test_only_a_later_choice_is_news(db_engine: AsyncEngine) -> None:
    email, off, on = "ada@example.test", MarketingChoice.UNSUBSCRIBED, MarketingChoice.RESUBSCRIBED
    async with async_sessionmaker(db_engine)() as session:
        first = await record_if_latest(session, email, off, AT)
        same = await record_if_latest(session, email, on, AT)
        older = await record_if_latest(session, email, on, AT - dt.timedelta(seconds=1))
        later = await record_if_latest(session, email, on, AT + dt.timedelta(seconds=1))
        await session.commit()

    assert (first, same, older, later) == (True, False, False, True)
    assert await recorded(db_engine) == 1


async def test_on_a_tie_the_unsubscribe_wins(db_engine: AsyncEngine) -> None:
    """Emailit's times may be whole seconds; stopping is the safe side."""
    email, off, on = "ada@example.test", MarketingChoice.UNSUBSCRIBED, MarketingChoice.RESUBSCRIBED
    async with async_sessionmaker(db_engine)() as session:
        resumed = await record_if_latest(session, email, on, AT)
        stopped = await record_if_latest(session, email, off, AT)
        again = await record_if_latest(session, email, off, AT)
        await session.commit()

    assert (resumed, stopped, again) == (True, True, False)
    async with db_engine.connect() as conn:
        assert (await conn.execute(text("SELECT choice FROM marketing_choices"))).scalar_one() == (
            "unsubscribed"
        )
