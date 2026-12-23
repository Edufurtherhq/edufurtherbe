"""What every private upload shares: the per-person bounds, and how the row
and the object are written together (intake files and message files,
decision 302; non-negotiable #8).

**Each surface counts its own uploads against the same numbers.** An intake
upload and a chat file are different tables, so each passes its own
uploader's rows in; the bound (`MAX_PENDING_UPLOADS`, the hourly
`INTAKE_UPLOADS_PER_HOUR`) and the refusal are one.

**Both counts race**, as intake's always have: a burst of simultaneous
uploads can pass them by a few. They bound abuse, not a number anybody relies
on, and the unused-upload sweep removes what is never used.

**The object and the row are not one transaction**, because Storage is not the
database. The row is written first, then the object, then the commit, so a
failed object write leaves no row; a failed commit takes the object back.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PendingUploadLimitReachedError
from app.domain.enums import IntakeFileType
from app.domain.intake_files import MAX_PENDING_UPLOADS, UPLOAD_RATE_WINDOW
from app.infra.db.per_user_cap import refuse_over_window
from app.infra.storage.supabase import StorageError, SupabaseStorage

logger = logging.getLogger(__name__)

__all__ = ["commit_with_object", "refuse_pending", "within_upload_rate"]


async def refuse_pending(session: AsyncSession, unused: Any, message: str) -> None:
    """Refuse a new upload while the person already holds `MAX_PENDING_UPLOADS`
    unused ones (``unused``: their rows that nothing uses yet)."""
    pending = (await session.execute(select(func.count()).where(unused))).scalar_one()
    if pending >= MAX_PENDING_UPLOADS:
        raise PendingUploadLimitReachedError(message, limit=MAX_PENDING_UPLOADS)


async def within_upload_rate(
    session: AsyncSession, *, mine: Any, created_at: Any, limit: int
) -> None:
    """Refuse an upload past `limit` in the last hour, saying when to retry (#281).

    ``mine`` is the uploader's rows, deleted or not, and ``created_at`` their
    upload time; counted by `per_user_cap.refuse_over_window`.
    """
    await refuse_over_window(
        session,
        scope=(mine,),
        created_at=created_at,
        window=UPLOAD_RATE_WINDOW,
        limit=limit,
        refusal=f"you have uploaded {limit} files in the last hour; try again later",
    )


async def commit_with_object(
    session: AsyncSession,
    storage: SupabaseStorage,
    *,
    key: str,
    payload: bytes,
    kind: IntakeFileType,
) -> None:
    """Write the object for a row already inserted, then commit both.

    A failed upload raises before the commit, so no row is kept. A failed
    commit takes the object back rather than leave personal data with nothing
    that would ever expire it.
    """
    await asyncio.to_thread(storage.upload, key, payload, kind.value)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        try:
            await asyncio.to_thread(storage.delete, key)
        except StorageError:
            logger.warning("private upload orphaned after a failed commit")
        raise
