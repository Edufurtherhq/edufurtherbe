"""What queues an Emailit member sync from a request (decision 377): a name or
role saved, a goal saved, a self-deletion. Each in the request's transaction,
so nothing waits on Emailit."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings
from conftest import add_user, api_token, bearer, build_api_app, client_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

ON = Settings(
    _env_file=None,
    emailit_member_sync_enabled=True,
    emailit_api_key=SecretStr("secret_test-emailit-key"),
    emailit_member_audience_complete_id="aud_done",
    emailit_member_audience_incomplete_id="aud_todo",
)


async def signed_in(engine: AsyncEngine) -> tuple[UUID, dict[str, str]]:
    auth_id = uuid4()
    async with engine.begin() as conn:
        user_id = await add_user(conn, f"hook-{auth_id}@example.test", auth_id=auth_id)
    return user_id, bearer(api_token(auth_id))


async def queued(engine: AsyncEngine, user_id: UUID) -> int:
    async with engine.connect() as conn:
        count = await conn.scalar(
            text(
                "SELECT count(*) FROM outbox_events "
                "WHERE entity_id = :u AND destination = 'emailit_member'"
            ),
            {"u": user_id},
        )
    return int(count or 0)


@pytest_asyncio.fixture
async def client(db_engine: AsyncEngine, api_storage: Any) -> AsyncIterator[httpx.AsyncClient]:
    async with client_for(build_api_app(db_engine, api_storage, ON)) as on:
        yield on


async def test_saving_a_name_queues_a_sync(
    db_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    user_id, headers = await signed_in(db_engine)

    response = await client.patch(
        f"/api/v1/users/{user_id}/profile", json={"first_name": "Ada"}, headers=headers
    )

    assert response.status_code < 300, response.text
    assert await queued(db_engine, user_id) == 1


async def test_saving_only_a_bio_queues_nothing(
    db_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    user_id, headers = await signed_in(db_engine)

    response = await client.patch(
        f"/api/v1/users/{user_id}/profile", json={"about_me": "Hello"}, headers=headers
    )

    assert response.status_code < 300, response.text
    assert await queued(db_engine, user_id) == 0


async def test_saving_a_goal_queues_a_sync(
    db_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    user_id, headers = await signed_in(db_engine)

    response = await client.put(
        f"/api/v1/users/{user_id}/goal", json={"notes": "Study in Canada"}, headers=headers
    )

    assert response.status_code < 300, response.text
    assert await queued(db_engine, user_id) == 1


async def test_deleting_the_account_queues_a_sync(
    db_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    user_id, headers = await signed_in(db_engine)

    response = await client.request(
        "DELETE", "/api/v1/me", json={"confirm": "DELETE"}, headers=headers
    )

    assert response.status_code == 204, response.text
    assert await queued(db_engine, user_id) == 1


async def test_starting_a_mentor_application_queues_a_sync(
    db_engine: AsyncEngine, client: httpx.AsyncClient
) -> None:
    """The profile flips `primary_role` to mentor, which is the contact's role
    for a member with no goal and no approval."""
    user_id, headers = await signed_in(db_engine)

    response = await client.post(
        f"/api/v1/users/{user_id}/mentor-profile", json={"headline": "Mentor"}, headers=headers
    )

    assert response.status_code == 201, response.text
    assert await queued(db_engine, user_id) == 1
