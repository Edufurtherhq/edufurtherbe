"""Bounds on how many rows one user may hold or make, in one statement each.

`keep_newest` keeps only a user's newest rows in a table that must not grow
without bound, read by the push subscriptions (`push_store`, ten browsers) and
the dismissed notices (`notice_store`, decision 356). `refuse_over_window` is
the per-person rate limit counted from rows on the database clock, read by
intake and message uploads (`uploads.within_upload_rate`) and the writing
assistant's daily limit (`writing_assist_store.record_call`). Rule 8's one
representation of each.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import delete, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import RateLimitedError
from app.domain.rate_limits import window_retry_after

__all__ = ["keep_newest", "refuse_over_window", "window_opened"]


async def keep_newest(
    session: AsyncSession, model: Any, owner: Any, user_id: UUID, *, newest: Any, keep: int
) -> None:
    """Delete ``user_id``'s rows of ``model`` beyond the ``keep`` newest by
    ``newest`` (the row id breaks a tie). ``owner`` is the model's user column.

    The caller holds the user's lock (`user_locks.lock_users`) when two writes
    at once could each keep one too many. Does not commit."""
    kept = (
        select(model.id)
        .where(owner == user_id)
        .order_by(newest.desc(), model.id.desc())
        .limit(keep)
    )
    await session.execute(delete(model).where(owner == user_id, model.id.not_in(kept)))


def window_opened(window: dt.timedelta) -> Any:
    """When a `window` ending now opened, on the database's clock: a row made
    after it is inside the window."""
    return func.now() - literal(window)


async def refuse_over_window(
    session: AsyncSession,
    *,
    scope: Sequence[Any],
    created_at: Any,
    window: dt.timedelta,
    limit: int,
    refusal: str,
) -> None:
    """Refuse with `refusal` once `scope`'s rows made in the last `window`
    number `limit` or more, saying when to retry.

    ``scope`` is the predicates that pick the person's rows (their own id,
    always: non-negotiable #5), and ``created_at`` the column their time is.
    **Counted on the database's clock**, the one `created_at` was written with,
    so app and database clocks can't disagree about the window.

    **`Retry-After` waits for enough rows to leave the window, not just the
    oldest.** The count can exceed the limit (a concurrent burst, or a lowered
    setting), and the next is allowed once it has fallen to `limit - 1`, which
    is when the `count - limit + 1`-th oldest row ages out.
    """
    in_window = (*scope, created_at > window_opened(window))
    count, now = (await session.execute(select(func.count(), func.now()).where(*in_window))).one()
    if count < limit:
        return
    freeing = (
        await session.execute(
            select(created_at).where(*in_window).order_by(created_at).offset(count - limit).limit(1)
        )
    ).scalar()
    raise RateLimitedError(
        refusal,
        # None only if rows left the window between the two reads: retry soon.
        retry_after_seconds=1 if freeing is None else window_retry_after(freeing, now, window),
    )
