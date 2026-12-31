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
from dataclasses import dataclass
from uuid import UUID, uuid4

from sqlalchemy import Update, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from app.core.errors import NO_SUCH_USER, NotFoundError
from app.domain.assets import (
    AssetKind,
    holds_picture,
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

#: Statements that read or write an existing ``users`` row, for the parity test.
#: `_point_at` targets `user_profiles` keyed on `user_id`, which cascades
#: from `users` — it carries no `users` predicate because it never joins it.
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
        async with self._engine.begin() as connection:
            async with timestamps_from_source(connection, "user_profiles"):
                result = await connection.execute(_point_at(user_id, kind, url))
            return result.rowcount > 0


def _column(kind: AssetKind) -> InstrumentedAttribute[str | None]:
    return Profile.avatar_url if kind is AssetKind.AVATAR else Profile.banner_url


def _point_at(user_id: UUID, kind: AssetKind, url: str | None) -> Update:
    return update(Profile).where(Profile.user_id == user_id).values({_column(kind).key: url})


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
    the image that was replaced, which is safe because every upload has an object
    of its own (`object_path`).

    **Upsert, for the same reason `upsert_profile` is one**: the profile row is
    created on first write, and `/me` reports `has_profile: false` until then. A
    plain `UPDATE` writes nothing for a user uploading a photo before they have
    ever saved a bio, and answers 200 having stored an object nothing points at.
    The two are pinned together by `test_first_write_creates_the_profile_row`,
    which drives both entry points against a user who has neither.
    """
    avatar = kind is AssetKind.AVATAR
    column = _column(kind)
    found = await session.execute(select(column).where(Profile.user_id == user_id))
    row = found.first()
    if row is None:
        values: dict[str, object] = {column.key: url}
        if avatar:
            values |= focus_columns(focus, looked=looked)
        # The other kind's first upload may write the row at the same moment.
        await session.execute(
            insert(Profile)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(index_elements=[Profile.user_id], set_=values)
        )
        return None

    previous: str | None = row[0]
    await session.execute(_point_at(user_id, kind, url))
    # Only a different picture resets the focus: the one already shown keeps its
    # URL (`store_image`), and a mentor's chosen crop of it still holds.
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
    column = _column(kind)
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
    await session.execute(_point_at(owner, kind, None))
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
    one it replaced, which the caller deletes.

    **Commits before it starts and when it is done**: no transaction is held
    while the image is worked on or Storage answers (decision 402), so what the
    caller had written is saved first. A failure in between leaves no object,
    since a public photo no profile names would never be deleted.

    **Every upload has an object of its own**, so deleting a replaced one can
    never take a later upload with it (#320). The picture already shown keeps
    its object, written again in place, and so its URL and its chosen crop.

    The blocking steps — decoding, detection, the synchronous storage client —
    run on worker threads, so a large photo does not stall other requests.
    The face is found in the **re-encoded** image, so the point matches the
    picture that is actually served.
    """
    shown = await _shown(session, user_id, kind)
    await session.commit()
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
    in_place = None if shown is None else storage.path_of(shown)
    if in_place is not None and holds_picture(in_place, user_id, kind, image.payload):
        url = await asyncio.to_thread(storage.upload, in_place, image.payload, image.content_type)
        still_shown = await _shown(session, user_id, kind) == url
        await session.rollback()
        if still_shown:
            return url, url
        # Removed or replaced while it was being written, so nothing shows it
        # and that clean-up may have run already: gone, and stored as new.
        await asyncio.to_thread(storage.drop_url, url)
    path = object_path(user_id, kind, image.payload, image.content_type, upload=uuid4().hex)
    committing = False
    try:
        url = await asyncio.to_thread(storage.upload, path, image.payload, image.content_type)
        await lock_image(session, user_id, kind)
        previous = await replace_url(session, user_id, kind, url, focus=focus, looked=looked)
        committing = True
        await session.commit()
    except Exception:
        # An upload that timed out may have worked, and so may a commit that
        # lost its answer: only then is the profile asked.
        url = storage.public_url(path)
        await session.rollback()
        saved = committing and await _shown(session, user_id, kind) == url
        await session.rollback()
        if not saved:
            await asyncio.to_thread(storage.drop_url, url)
        raise
    return url, previous


async def _shown(session: AsyncSession, user_id: UUID, kind: AssetKind) -> str | None:
    return await session.scalar(select(_column(kind)).where(Profile.user_id == user_id))


async def lock_image(session: AsyncSession, user_id: UUID, kind: AssetKind) -> None:
    """One write at a time to a user's image of one kind, until the transaction
    ends, so two uploads at once each report the one they replaced."""
    await xact_lock(session, LockNamespace.IMAGE, f"{user_id}:{kind}")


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
