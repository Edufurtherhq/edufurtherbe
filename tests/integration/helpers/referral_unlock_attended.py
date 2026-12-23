"""What `test_referral_unlock_attended.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID, uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_session, make_public_mentor
from tests.integration.helpers.api_credit_refunds import balance_of
from tests.integration.helpers.api_referrals import (
    CLAIM,
    COMPLETE,
    invite,
    seed,
)

from app.domain.credits import LevelFacts, level_allowance
from conftest import api_token, bearer, default_ladder

LADDER = default_ladder()


#: Level 1, 2 and 3 on the default ladder, from the rule rather than literals.
ONBOARDED = level_allowance(
    LevelFacts(onboarded=True, invited=False, unlocked=False, attended=False), LADDER
)


#: Decision 370: attending alone is level 2, as an invite alone is.
ATTENDED = level_allowance(
    LevelFacts(onboarded=True, invited=False, unlocked=False, attended=True), LADDER
)


UNLOCKED = level_allowance(
    LevelFacts(onboarded=True, invited=True, unlocked=True, attended=True), LADDER
)


async def an_onboarded_referrer(
    client: httpx.AsyncClient, engine: AsyncEngine
) -> tuple[UUID, UUID]:
    """A mentee who finished onboarding through the API: level 1, paid."""
    referrer = uuid4()
    referrer_id = await seed(engine, referrer)
    assert (await client.post(COMPLETE, headers=bearer(api_token(referrer)))).status_code == 201
    assert await balance_of(engine, referrer_id) == ONBOARDED
    return referrer, referrer_id


async def qualify_an_invitee(
    client: httpx.AsyncClient, engine: AsyncEngine, referrer: UUID
) -> None:
    """An invitee of ``referrer`` claims and finishes onboarding."""
    invitee = uuid4()
    await seed(engine, invitee)
    code = (await invite(client, referrer, f"{invitee}@example.com")).json()["code"]
    token = bearer(api_token(invitee))
    assert (await client.post(CLAIM, json={"code": code}, headers=token)).status_code < 300
    assert (await client.post(COMPLETE, headers=token)).status_code < 300


async def a_session_attended_by(
    engine: AsyncEngine, mentee: UUID, *, status: str, mentor_came: bool, mentee_came: bool = True
) -> UUID:
    mentor = await make_public_mentor(engine, f"unlock-{uuid4().hex[:8]}")
    return await add_session(
        engine,
        mentor,
        mentee=mentee,
        status=status,
        attendance="attended" if mentor_came else "pending",
        mentee_attendance="attended" if mentee_came else "pending",
    )
