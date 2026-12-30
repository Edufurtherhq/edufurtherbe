"""Deleting rows past their time, or counting them in a dry run."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["delete_past"]


async def delete_past(
    session: AsyncSession, model: Any, past: ColumnElement[bool], *, dry_run: bool
) -> int:
    """Delete every ``model`` row ``past`` names, and say how many; a dry run
    only counts them. One statement, for a table that stays small: a large one
    deletes in batches (`idempotency.sweep_expired_keys`). Does not commit."""
    if dry_run:
        return int(await session.scalar(select(func.count()).select_from(model).where(past)) or 0)
    deleted = await session.execute(delete(model).where(past).returning(model.id))
    return len(deleted.all())
