"""What `test_wrap_invites.py` shares with other test modules."""

from __future__ import annotations

import hashlib
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine


async def unsubscribe(engine: AsyncEngine, user: uuid.UUID, choice: str = "unsubscribed") -> None:
    """Record the mentor's latest Emailit choice (decision 381), an unsubscribe
    unless told otherwise."""
    async with engine.begin() as conn:
        email = await conn.scalar(text("SELECT email FROM users WHERE id = :u"), {"u": user})
        digest = hashlib.sha256(str(email).strip().lower().encode()).digest()
        await conn.execute(
            text(
                "INSERT INTO marketing_choices (address_hash, choice, chosen_at) "
                "VALUES (:h, :c, now())"
            ),
            {"h": digest, "c": choice},
        )
