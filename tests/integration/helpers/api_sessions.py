"""What `test_api_sessions.py` shares with other test modules."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, grant_admin

STARTS_AT = datetime(2026, 9, 1, 14, 0, tzinfo=UTC)


async def make_user(
    engine: AsyncEngine, auth_id: UUID, email: str, *, mentor: bool = False, admin: bool = False
) -> UUID:
    async with engine.begin() as conn:
        user_id = await add_user(
            conn,
            email,
            auth_id=auth_id,
            first_name="Ada",
            primary_role="mentor" if mentor else "mentee",
            timezone="Africa/Lagos",
        )
        if mentor:
            await conn.execute(
                text("INSERT INTO mentor_profiles (user_id, headline) VALUES (:u, 'M')"),
                {"u": user_id},
            )
        if admin:
            await grant_admin(conn, user_id)
    return user_id


async def make_session(
    engine: AsyncEngine,
    mentor_id: UUID,
    mentee_id: UUID,
    *,
    status: str = "cancelled",
    starts_at: datetime = STARTS_AT,
    message: str | None = "please help with my SOP",
    with_event: bool = False,
) -> UUID:
    async with engine.begin() as conn:
        session_id = (
            await conn.execute(
                text(
                    "INSERT INTO sessions (mentor_id, mentee_id, status, starts_at, "
                    "duration_minutes, booking_message) "
                    "VALUES (:m, :e, :s, :t, 45, :b) RETURNING id"
                ),
                {"m": mentor_id, "e": mentee_id, "s": status, "t": starts_at, "b": message},
            )
        ).scalar_one()
        if with_event:
            await conn.execute(
                text(
                    "INSERT INTO session_events (session_id, to_status, actor_type) "
                    "VALUES (:s, 'cancelled', "
                    "'system')"
                ),
                {"s": session_id},
            )
    return session_id


def sessions_url(user_id: UUID) -> str:
    return f"/api/v1/users/{user_id}/sessions"


async def pair(engine: AsyncEngine, tag: str) -> tuple[UUID, UUID, UUID, UUID]:
    """A mentor and a mentee, with their auth ids."""
    mentor_auth, mentee_auth = uuid4(), uuid4()
    mentor = await make_user(engine, mentor_auth, f"mentor-{tag}@example.test", mentor=True)
    mentee = await make_user(engine, mentee_auth, f"mentee-{tag}@example.test")
    return mentor, mentor_auth, mentee, mentee_auth


async def delete_account(engine: AsyncEngine, user_id: UUID) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text("UPDATE users SET deleted_at = now() WHERE id = :u"), {"u": user_id}
        )
