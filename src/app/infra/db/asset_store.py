"""The database side of asset re-hosting.

Same shape and the same reason as ``provisioning_store.py``: ``scripts/`` is
outside ``mypy``, ``bandit`` and the coverage floor, so SQL written there is
checked by ruff alone (tier-2 row 44).

``LIVE`` is imported rather than re-typed. This module is the second consumer,
which is why the predicate moved to ``infra/db/predicates.py`` in this change.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import bindparam, insert, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.errors import NO_SUCH_USER, NotFoundError
from app.domain.assets import (
    AssetKind,
    is_legacy_default_banner,
    legacy_banner_url,
    legacy_image_url,
    object_path,
)
from app.domain.images import process
from app.infra.db.avatar_focus_store import focus_columns
from app.infra.db.locks import LockNamespace, xact_lock
from app.infra.db.models.user import User
from app.infra.db.models.user import UserProfile as Profile
from app.infra.db.predicates import LIVE
from app.infra.db.triggers import timestamps_from_source
from app.infra.images.faces import FaceDetectionError, avatar_focus
from app.infra.storage.supabase import SupabaseStorage

logger = logging.getLogger(__name__)

#: Users with a profile row, and whatever images they hold. A LEFT JOIN because
#: only 19 of 43 dev users have a profile at all, and the avatar lives on
#: `users`' profile row while the banner lives on the same row — both nullable.
WITH_ASSETS = (
    select(User.id, User.email, Profile.avatar_url, Profile.banner_url)
    .join(Profile, Profile.user_id == User.id)
    .where(LIVE)
    .order_by(User.id)
)

# `target_user`, not `user_id`: SQLAlchemy reserves a bind parameter named after
# a column of the table being updated for its own SET clause, and the collision
# surfaces as a CompileError at execution rather than at construction.
SET_AVATAR = (
    update(Profile)
    .where(Profile.user_id == bindparam("target_user"))
    .values(avatar_url=bindparam("url"))
)

SET_BANNER = (
    update(Profile)
    .where(Profile.user_id == bindparam("target_user"))
    .values(banner_url=bindparam("url"))
)

#: Statements that read or write an existing ``users`` row, for the parity test.
#: The two `UPDATE`s target `user_profiles` keyed on `user_id`, which cascades
#: from `users` — they carry no `users` predicate because they never join it.
USER_STATEMENTS = (WITH_ASSETS,)


@dataclass(frozen=True, slots=True)
class ProfileAssets:
    """One user's images, as the migration sees them."""

    user_id: UUID
    email: str
    avatar_url: str | None
    banner_url: str | None

    def url_for(self, kind: AssetKind) -> str | None:
        """Absolute, so deciding and fetching read the same address. The
        placeholder banner reads as no banner, as it does at load."""
        if kind is AssetKind.AVATAR:
            return legacy_image_url(self.avatar_url)
        return legacy_banner_url(self.banner_url)

    @property
    def has_placeholder_banner(self) -> bool:
        return is_legacy_default_banner(self.banner_url)


class AssetStore:
    """Reads what needs re-hosting and records where it went."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def profiles(self) -> list[ProfileAssets]:
        async with self._engine.connect() as connection:
            rows = (await connection.execute(WITH_ASSETS)).all()
        return [
            ProfileAssets(user_id=row[0], email=row[1], avatar_url=row[2], banner_url=row[3])
            for row in rows
        ]

    async def record(self, user_id: UUID, kind: AssetKind, url: str | None) -> bool:
        """Point the column at the re-hosted object, or at nothing (``None``).

        **The trigger is held off**, for the same reason provisioning holds it:
        ``user_profiles.updated_at`` carries Bubble's Modified Date, and moving a
        file is not a modification of the user's data. Without this, re-hosting
        rewrites every migrated profile timestamp to the run clock.
        """
        statement = SET_AVATAR if kind is AssetKind.AVATAR else SET_BANNER
        async with self._engine.begin() as connection:
            async with timestamps_from_source(connection, "user_profiles"):
                result = await connection.execute(statement, {"target_user": user_id, "url": url})
            return result.rowcount > 0


async def replace_url(
    session: AsyncSession,
    user_id: UUID,
    kind: AssetKind,
    url: str,
    *,
    focus: tuple[float, float] | None = None,
    looked: bool = False,
) -> str | None:
    """Point the column at a newly uploaded object; return what it held before.

    **The trigger is not held off here, and that is the difference from
    `AssetStore.record`.** Re-hosting a file is not a modification of the user's
    data, so the migration preserves Bubble's timestamp. A user changing their
    own photo *is* one, and `updated_at` should say so.

    The previous URL is read rather than returned by the `UPDATE`: PostgreSQL's
    `RETURNING` yields the new row, not the old one. The caller uses it to remove
    the image that was replaced — which is safe because object paths are keyed on
    the user as well as the content, so no two profiles share an object.

    **Upsert, for the same reason `upsert_profile` is one**: the profile row is
    created on first write, and `/me` reports `has_profile: false` until then. A
    plain `UPDATE` writes nothing for a user uploading a photo before they have
    ever saved a bio, and answers 200 having stored an object nothing points at.
    The two are pinned together by `test_first_write_creates_the_profile_row`,
    which drives both entry points against a user who has neither.
    """
    avatar = kind is AssetKind.AVATAR
    column = Profile.avatar_url if avatar else Profile.banner_url
    found = await session.execute(select(column).where(Profile.user_id == user_id))
    row = found.first()
    if row is None:
        values: dict[str, object] = {column.key: url}
        if avatar:
            values |= focus_columns(focus, looked=looked)
        await session.execute(insert(Profile).values(user_id=user_id, **values))
        return None

    previous: str | None = row[0]
    statement = SET_AVATAR if avatar else SET_BANNER
    await session.execute(statement, {"target_user": user_id, "url": url})
    # Only a different picture resets the focus. Object paths are content
    # hashes, so the same file uploaded again is the same URL — and a mentor's
    # chosen crop of it still holds.
    if avatar and previous != url:
        await session.execute(
            update(Profile)
            .where(Profile.user_id == user_id)
            .values(**focus_columns(focus, looked=looked))
        )
    return previous


async def clear_image(session: AsyncSession, user_id: UUID, kind: AssetKind) -> str | None:
    """Unset one image; return the URL it held, or ``None`` if there was none.

    The design's "Remove image" for the banner (the cover falls back to
    `cover_color` and `cover_art`) and "Remove photo" for the avatar (the UI
    falls back to initials). Removing the avatar clears its focus too, and that
    is **the trigger's job, not this function's**: `trg_clear_stale_avatar_focus`
    nulls the focus whenever `avatar_url` changes without the focus being set in
    the same write — the one rule for "a crop belongs to its photo".

    The row is locked while the old URL is read, so two removals cannot both
    report the same object for deletion — the second finds nothing. Does not
    commit; the caller deletes the object after it has.
    """
    column = Profile.avatar_url if kind is AssetKind.AVATAR else Profile.banner_url
    # **Scoped to the live owner in the statement itself**, as every owner write
    # must be: `OwnerDep` resolved the caller a moment ago, but an account
    # soft-deleted since then must not have its profile written. The user row
    # is locked too, so the deletion cannot land between this read and the write.
    owner = (
        await session.execute(select(User.id).where(User.id == user_id, LIVE).with_for_update())
    ).scalar_one_or_none()
    if owner is None:
        raise NotFoundError(NO_SUCH_USER)
    found = await session.execute(select(column).where(Profile.user_id == owner).with_for_update())
    previous = found.scalar_one_or_none()
    if previous is None:
        return None
    await session.execute(
        update(Profile).where(Profile.user_id == owner).values({column.key: None})
    )
    return str(previous)


async def store_image(
    session: AsyncSession,
    storage: SupabaseStorage,
    kind: AssetKind,
    user_id: UUID,
    payload: bytes,
) -> tuple[str, str | None]:
    """Validate, re-encode, store, find the face, point the profile at it.

    **The one pipeline** for an image entering a profile: the upload endpoint
    and the demo seed both call it, so a demo avatar is processed, stored and
    focused exactly as a mentor's own upload is. Returns the new URL and the
    one it replaced. Does not commit.

    The blocking steps — decoding, detection, the synchronous storage client —
    run on worker threads, so a large photo does not stall other requests.
    The face is found in the **re-encoded** image, so the point matches the
    picture that is actually served.
    """
    image = await asyncio.to_thread(process, payload, kind)
    # **Before the upload**, so nothing detection does can leave a stored
    # object that no profile points at.
    focus, looked = None, False
    if kind is AssetKind.AVATAR:
        try:
            focus, looked = await asyncio.to_thread(avatar_focus, image.payload), True
        except FaceDetectionError:
            # Never a reason to refuse a photo. Left unprocessed for the backfill.
            logger.warning("face detection failed on upload", extra={"user_id": str(user_id)})
    path = object_path(user_id, kind, image.payload, image.content_type)
    # **Before the storage write, held to the caller's commit**, so a clean-up
    # deleting this same object cannot run between the write and the pointer.
    await lock_image(session, user_id, kind)
    url = await asyncio.to_thread(storage.upload, path, image.payload, image.content_type)
    previous = await replace_url(session, user_id, kind, url, focus=focus, looked=looked)
    return url, previous


async def lock_image(session: AsyncSession, user_id: UUID, kind: AssetKind) -> None:
    """Serialise writing one user's image of one kind with deleting it (#320).

    Held until the transaction ends. Object paths are content-addressed and
    keyed on the user and kind, so the same file uploaded again lands on the
    same object: an upload rewriting it and a clean-up deleting it must not
    interleave. Per user and kind, because a path is only ever referenced by
    that user's column of that kind.
    """
    await xact_lock(session, LockNamespace.IMAGE, f"{user_id}:{kind}")


async def _finish_in_thread(call: Callable[[str], bool], argument: str) -> bool:
    """Run ``call`` on a worker thread, and **finish it even if cancelled**.

    A cancelled `asyncio.to_thread` leaves the thread running while the caller
    unwinds, and unwinding ends the transaction that holds the image lock, so a
    delete still in flight could land after an identical upload took the lock
    and committed. Waiting for the thread before re-raising keeps the lock held
    until the delete has actually finished.

    **However often it is cancelled** (#362): each wait is shielded and a cancel
    is only noted, so a second cancel cannot interrupt the wait the first one
    started. The first cancel is re-raised, after the thread is done, and a
    failure of the thread's own is logged first, since the cancel replaces it.
    Bounded by the storage client's timeout and retry cap. A loop shutting down
    that cancels this task's thread wrapper too ends the wait early, but then
    the database connection closes with it and the lock goes either way.
    """
    task = asyncio.ensure_future(asyncio.to_thread(call, argument))
    cancel: asyncio.CancelledError | None = None
    while not task.done():
        try:
            # `wait`, not `await task`: cancelling the waiter leaves the task
            # alone, and a finished task's own failure is not raised here.
            await asyncio.wait({task})
        except asyncio.CancelledError as exc:
            cancel = cancel or exc
    if cancel is not None:
        if not task.cancelled() and task.exception() is not None:
            logger.warning(
                "an image delete failed while its request was cancelled",
                exc_info=task.exception(),
            )
        raise cancel
    return task.result()


async def release_image(
    session: AsyncSession, storage: SupabaseStorage, user_id: UUID, kind: AssetKind, url: str
) -> bool:
    """Delete an image the profile no longer points at; ``True`` if one was removed.

    **Race-free against an upload of the same bytes (#320).** Under the lock
    `store_image` holds from before its storage write until its commit, this
    re-reads the column and deletes the object only if the profile does not
    point at it. So either the upload committed first and the object is kept,
    or the delete runs first and the upload's write lands after it.

    Only a **live** account's profile keeps the object: a user soft-deleted
    since the re-upload holds nothing worth keeping, so the clean-up proceeds.

    Run after the change that dropped the reference has committed. **Never
    fatal**, `drop_url`'s contract: a failure leaves an orphan and is logged,
    never raised into a change that is already done. Commits its own
    transaction to release the lock.
    """
    column = Profile.avatar_url if kind is AssetKind.AVATAR else Profile.banner_url
    try:
        await lock_image(session, user_id, kind)
        live = await session.scalar(
            select(Profile.user_id)
            .join(User, User.id == Profile.user_id)
            .where(Profile.user_id == user_id, column == url, LIVE)
        )
        dropped = False if live is not None else await _finish_in_thread(storage.drop_url, url)
        await session.commit()
    except SQLAlchemyError:
        logger.warning("could not check a replaced image before deleting it", exc_info=True)
        await session.rollback()
        return False
    return dropped


async def stored_avatar_focus(session: AsyncSession, user_id: UUID) -> tuple[object, object]:
    """The avatar focus as stored now — `(None, None)` when there is none.

    Read back rather than taken from the detector, because what an upload
    leaves stored is not always what it detected: the same photo uploaded again
    keeps a mentor's chosen crop.
    """
    row = (
        await session.execute(
            select(Profile.avatar_focus_x, Profile.avatar_focus_y).where(Profile.user_id == user_id)
        )
    ).first()
    return (None, None) if row is None else (row[0], row[1])
