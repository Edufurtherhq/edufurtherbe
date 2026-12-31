"""An image's clean-up must never delete a picture uploaded since (#320).

Every upload has an object of its own, so the clean-up of one removed or
replaced can run whenever it likes: before a re-upload of the same file, after
it, or in the middle of it.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from tests.integration.factories import until_blocked

from app.domain.assets import AssetKind
from app.infra.db import asset_store
from app.infra.db.asset_store import clear_image, lock_image, replace_url, store_image
from app.infra.storage.supabase import SupabaseStorage
from conftest import FakeStorage, add_user, image_bytes, storage_for

pytestmark = [pytest.mark.db, pytest.mark.asyncio]

KINDS = [AssetKind.AVATAR, AssetKind.BANNER]


async def make_user(engine: AsyncEngine) -> UUID:
    async with engine.begin() as conn:
        return await add_user(
            conn,
            f"race-{uuid4().hex[:8]}@example.com",
            auth_id=uuid4(),
            first_name="Ada",
            primary_role="mentee",
            timezone="Africa/Lagos",
        )


async def stored_url(engine: AsyncEngine, user_id: UUID, kind: AssetKind) -> str | None:
    column = "avatar_url" if kind is AssetKind.AVATAR else "banner_url"
    async with engine.connect() as conn:
        return (
            await conn.execute(
                text(f"SELECT {column} FROM user_profiles WHERE user_id = :u"),  # noqa: S608
                {"u": user_id},
            )
        ).scalar_one_or_none()


async def upload(
    engine: AsyncEngine, storage: SupabaseStorage, user_id: UUID, kind: AssetKind, payload: bytes
) -> tuple[str, str | None]:
    """The new URL, and the one it replaced."""
    async with AsyncSession(engine) as session:
        return await store_image(session, storage, kind, user_id, payload)


def object_exists(fake: FakeStorage, url: str) -> bool:
    return any(url.endswith(path) for path in fake.objects)


@pytest.mark.parametrize("kind", KINDS)
async def test_a_reupload_before_the_cleanup_keeps_its_own_object(
    db_engine: AsyncEngine, kind: AssetKind
) -> None:
    """Removal commits, the same file is uploaded again, then the clean-up runs."""
    fake = FakeStorage()
    storage = storage_for(fake)
    payload = image_bytes("JPEG", (300, 300))
    user_id = await make_user(db_engine)
    original, _ = await upload(db_engine, storage, user_id, kind, payload)

    async with AsyncSession(db_engine) as removal:
        previous = await clear_image(removal, user_id, kind)
        await removal.commit()
    again, _ = await upload(db_engine, storage, user_id, kind, payload)
    assert previous == original
    dropped = storage.drop_url(original)

    assert dropped is True
    assert await stored_url(db_engine, user_id, kind) == again
    assert object_exists(fake, again), "the clean-up deleted the object the profile points at"
    assert not object_exists(fake, original)


@pytest.mark.isolated_db
@pytest.mark.parametrize("kind", KINDS)
async def test_a_removal_while_the_shown_picture_is_written_again(
    db_engine: AsyncEngine, kind: AssetKind
) -> None:
    """The removal and its clean-up both finish before the write in place lands:
    no object is left that nothing points at, and the upload still counts."""
    fake = FakeStorage()
    storage = storage_for(fake)
    payload = image_bytes("JPEG", (300, 300))
    user_id = await make_user(db_engine)
    original, _ = await upload(db_engine, storage, user_id, kind, payload)
    loop = asyncio.get_running_loop()
    real = fake.handle
    removed: list[str | None] = []

    async def remove() -> None:
        async with AsyncSession(db_engine) as removal:
            removed.append(await clear_image(removal, user_id, kind))
            await removal.commit()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method in ("POST", "PUT") and not removed:
            asyncio.run_coroutine_threadsafe(remove(), loop).result(10)
            storage.drop_url(original)
        return real(request)

    fake.handle = handle  # type: ignore[method-assign]
    again, replaced = await upload(db_engine, storage_for(fake), user_id, kind, payload)

    assert removed == [original]
    assert (again != original, replaced) == (True, None)
    assert await stored_url(db_engine, user_id, kind) == again
    assert [url for url in (original, again) if object_exists(fake, url)] == [again]


@pytest.mark.isolated_db
@pytest.mark.parametrize("kind", KINDS)
async def test_two_uploads_at_once_each_name_the_one_they_replaced(
    db_engine: AsyncEngine, kind: AssetKind
) -> None:
    """The second waits for the first's pointer, so neither object is left with
    nothing that would delete it."""
    storage = storage_for(FakeStorage())
    user_id = await make_user(db_engine)
    original, _ = await upload(db_engine, storage, user_id, kind, image_bytes("JPEG", (300, 300)))
    first = f"{original}-first"

    async with AsyncSession(db_engine) as session:
        await lock_image(session, user_id, kind)
        second = asyncio.create_task(
            upload(db_engine, storage, user_id, kind, image_bytes("JPEG", (320, 320)))
        )
        await until_blocked(db_engine, second)
        assert await replace_url(session, user_id, kind, first) == original
        await session.commit()

    assert (await second)[1] == first


@pytest.mark.isolated_db
async def test_a_first_avatar_and_a_first_banner_at_once_are_both_kept(
    db_engine: AsyncEngine,
) -> None:
    storage = storage_for(FakeStorage())
    user_id = await make_user(db_engine)

    async with AsyncSession(db_engine) as session:
        await replace_url(session, user_id, AssetKind.AVATAR, "https://example.com/first")
        banner = asyncio.create_task(
            upload(db_engine, storage, user_id, AssetKind.BANNER, image_bytes("JPEG", (320, 320)))
        )
        await until_blocked(db_engine, banner)
        await session.commit()

    url, _ = await banner
    assert await stored_url(db_engine, user_id, AssetKind.BANNER) == url
    assert await stored_url(db_engine, user_id, AssetKind.AVATAR) == "https://example.com/first"


@pytest.mark.parametrize("failure", ["upload", "pointer"])
async def test_a_failed_upload_leaves_no_public_photo(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Nothing would ever delete it: no profile names it, and an account's
    deletion removes only what its profile names."""
    fake = FakeStorage(upload_fails="lost" if failure == "upload" else False)
    user_id = await make_user(db_engine)
    if failure == "pointer":

        async def refused(*_: Any, **__: Any) -> None:
            raise RuntimeError("no connection")

        monkeypatch.setattr(asset_store, "replace_url", refused)

    with pytest.raises((httpx.ReadTimeout, RuntimeError)):
        await upload(
            db_engine, storage_for(fake), user_id, AssetKind.AVATAR, image_bytes("JPEG", (300, 300))
        )

    assert len(fake.uploads) == 1
    assert fake.objects == {}


async def test_a_commit_that_lost_its_answer_keeps_the_photo_it_saved(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeStorage()
    user_id = await make_user(db_engine)

    async with AsyncSession(db_engine) as session:
        real, commits = session.commit, 0

        async def commit() -> None:
            nonlocal commits
            commits += 1
            await real()
            if commits == 2:
                raise RuntimeError("the connection dropped")

        monkeypatch.setattr(session, "commit", commit)
        with pytest.raises(RuntimeError):
            await store_image(
                session,
                storage_for(fake),
                AssetKind.AVATAR,
                user_id,
                image_bytes("JPEG", (300, 300)),
            )

    shown = await stored_url(db_engine, user_id, AssetKind.AVATAR)
    assert shown is not None and object_exists(fake, shown)
