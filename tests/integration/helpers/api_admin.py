"""What `test_api_admin.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, grant_admin

ADMIN = "/api/v1/admin"


async def make_user(
    engine: AsyncEngine,
    auth_id: UUID,
    email: str,
    *,
    role: str | None = None,
    revoked: bool = False,
) -> UUID:
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            email,
            auth_id=auth_id,
            first_name="Ada",
            primary_role="mentee",
            timezone="UTC",
        )
        if role:
            await grant_admin(conn, user_id, role, revoked=revoked)
    return user_id


async def add_institution(
    engine: AsyncEngine, name: str, *, status: str = "pending_review", creator: UUID | None = None
) -> UUID:
    async with engine.begin() as conn:
        if creator is None:
            creator = await add_user(
                conn, f"creator-{uuid4()}@example.com", primary_role="mentee", timezone="UTC"
            )
        return (
            await conn.execute(
                text(
                    "INSERT INTO institutions (name, source, status, created_by) "
                    "VALUES (:n, 'manual', :s, :b) RETURNING id"
                ),
                {"n": name, "s": status, "b": creator},
            )
        ).scalar_one()


async def queued_for(engine: AsyncEngine, user_id: UUID) -> list[tuple[str, Any]]:
    async with engine.begin() as conn:
        return [
            # `enqueue` flattens variables into the payload beside the
            # recipient rather than nesting them, so the extras are what is left
            # once the recipient is removed.
            (
                str(row["event_type"]),
                {k: v for k, v in row["payload"].items() if k != "recipient_id"},
            )
            for row in (
                await conn.execute(
                    text(
                        "SELECT event_type, payload FROM outbox_events "
                        "WHERE payload ->> 'recipient_id' = :u ORDER BY created_at, id"
                    ),
                    {"u": str(user_id)},
                )
            ).mappings()
        ]
