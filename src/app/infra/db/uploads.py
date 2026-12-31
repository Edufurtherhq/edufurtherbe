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
database. The row is saved first, then the object, so nothing is held open while
Storage answers (decision 402) and an object always has a row the unused-upload
sweep can find it by. A failed upload takes both back.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any

import httpx
from sqlalchemy import Delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PendingUploadLimitReachedError
from app.domain.enums import IntakeFileType
from app.domain.intake_files import MAX_PENDING_UPLOADS, UPLOAD_RATE_WINDOW
from app.infra.db.per_user_cap import refuse_over_window
from app.infra.storage.supabase import StorageError, SupabaseStorage

logger = logging.getLogger(__name__)

#: How long an upload may still be running: its row is saved before its object.
MAY_BE_UPLOADING = dt.timedelta(minutes=10)

__all__ = ["MAY_BE_UPLOADING", "refuse_pending", "save_then_store", "within_upload_rate"]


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


async def save_then_store(
    session: AsyncSession,
    storage: SupabaseStorage,
    *,
    undo: Delete,
    key: str,
    payload: bytes,
    kind: IntakeFileType,
) -> None:
    """Commit a row already inserted, then write its object. A failed upload is
    raised after both are gone; ``undo`` deletes the row."""
    await session.commit()
    try:
        await asyncio.to_thread(storage.upload, key, payload, kind.value)
    except Exception as failure:
        await _take_back(session, storage, undo, key, failure)
        raise


async def _take_back(
    session: AsyncSession, storage: SupabaseStorage, undo: Delete, key: str, failure: Exception
) -> None:
    """**The object before the row**: an upload that timed out may have worked,
    and personal data nothing points at would never expire. One that cannot be
    deleted now, or that got no answer and may yet arrive, keeps its row, and
    the sweep removes both."""
    try:
        may_arrive = not await asyncio.to_thread(storage.delete, key) and isinstance(
            failure, httpx.TransportError
        )
    except StorageError:
        may_arrive = True
    if may_arrive:
        logger.warning("a failed upload is left for the sweep")
        return
    await session.execute(undo)
    await session.commit()
