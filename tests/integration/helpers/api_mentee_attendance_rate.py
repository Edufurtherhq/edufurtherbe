"""What `test_api_mentee_attendance_rate.py` shares with other test modules."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine

from conftest import add_user, api_token, bearer


async def a_pair(engine: AsyncEngine, tag: str) -> dict[str, Any]:
    """A mentor and a mentee, and the headers for each."""
    mentor_auth, mentee_auth = uuid4(), uuid4()
    async with engine.begin() as conn:
        mentor = await add_user(
            conn,
            f"mentor-{tag}@example.test",
            auth_id=mentor_auth,
            first_name="Ada",
            primary_role="mentor",
            timezone="Africa/Lagos",
        )
        mentee = await add_user(
            conn,
            f"mentee-{tag}@example.test",
            auth_id=mentee_auth,
            first_name="Mo",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )
    return {
        "mentor": mentor,
        "mentee": mentee,
        "mentor_headers": bearer(api_token(mentor_auth)),
        "mentee_headers": bearer(api_token(mentee_auth)),
    }
