"""What `test_api_slots.py` shares with other test modules."""

from __future__ import annotations

import datetime as dt
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user

LAGOS = "Africa/Lagos"


def at(day: dt.date, moment: str) -> dt.datetime:
    """A UTC instant on a given day. Lagos is UTC+1, so 09:00 there is 08:00Z."""
    return dt.datetime.combine(day, dt.time.fromisoformat(moment), tzinfo=dt.UTC)


async def make_mentor(
    engine: AsyncEngine,
    tag: str,
    *,
    approved: bool = True,
    listed: bool = True,
    duration: int = 45,
    notice: int | None = 0,
    active_type: bool = True,
    deleted_type: bool = False,
    config: bool = True,
    windows: bool = True,
) -> tuple[UUID, UUID]:
    """A mentor, their offering, and their weekly availability.

    Returns the mentor's user id and the session type id. Every knob here is a
    reason the endpoint might refuse, so a refusal test flips exactly one.
    """
    async with engine.begin() as conn:
        mentor = await add_user(
            conn,
            f"mentor-{tag}@example.test",
            auth_id=uuid4(),
            first_name="Ada",
            primary_role="mentor",
            timezone=LAGOS,
        )
        await conn.execute(
            text(
                "INSERT INTO mentor_profiles (user_id, headline, approval_status, listing_status) "
                "VALUES (:u, 'M', :a, :l)"
            ),
            {
                "u": mentor,
                "a": "approved" if approved else "pending",
                "l": "listed" if listed else "unlisted",
            },
        )
        session_type = (
            await conn.execute(
                text(
                    "INSERT INTO session_types (mentor_user_id, name, is_active) "
                    "VALUES (:u, 'General Mentorship', :active) RETURNING id"
                ),
                {"u": mentor, "active": active_type},
            )
        ).scalar_one()
        if config:
            # `notice=None` omits the column so it takes its server default —
            # the platform's 24-hour floor. Every other caller passes `0`, which
            # is what keeps a notice window out of the way of the slot maths.
            # Naming the column unconditionally, as this did, meant no test here
            # could exercise the default at all.
            columns = "(session_type_id, duration_minutes"
            values = "(:t, :d"
            params: dict[str, object] = {"t": session_type, "d": duration}
            if notice is not None:
                columns += ", min_notice_minutes"
                values += ", :n"
                params["n"] = notice
            await conn.execute(
                text(f"INSERT INTO session_type_booking_configs {columns}) VALUES {values})"),  # noqa: S608
                params,
            )
        if deleted_type:
            # Soft-deleted after its config exists, which is the order a real
            # deletion happens in — the config row stays and the join still finds
            # it, so only the predicate keeps this offering out.
            await conn.execute(
                text("UPDATE session_types SET deleted_at = now() WHERE id = :t"),
                {"t": session_type},
            )
        if windows:
            # Every weekday, so no test depends on the date it runs on.
            for day_of_week in range(7):
                await conn.execute(
                    text(
                        "INSERT INTO availability_rules "
                        "(mentor_user_id, day_of_week, start_time, end_time, timezone) "
                        "VALUES (:u, :d, '09:00', '12:00', :z)"
                    ),
                    {"u": mentor, "d": day_of_week, "z": LAGOS},
                )
    return mentor, session_type


async def make_mentee(engine: AsyncEngine, tag: str) -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            f"mentee-{tag}@example.test",
            auth_id=uuid4(),
            first_name="Bo",
            primary_role="mentee",
            timezone="UTC",
        )
