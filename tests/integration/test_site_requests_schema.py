"""What `site_requests` guarantees (PRD 36): the checks `alembic check` cannot see."""

from __future__ import annotations

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.domain.enums import SiteRequestKind

pytestmark = [pytest.mark.db, pytest.mark.anyio]


async def store(engine: AsyncEngine, kind: str, payload: str, email: str) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO site_requests (kind, payload, contact_email) "
                "VALUES (:kind, CAST(:payload AS jsonb), :email)"
            ),
            {"kind": kind, "payload": payload, "email": email},
        )


@pytest.mark.parametrize("kind", SiteRequestKind)
async def test_every_form_can_be_stored(db_engine: AsyncEngine, kind: SiteRequestKind) -> None:
    await store(db_engine, kind, '{"name": "Ada"}', f"{kind}@example.test")

    async with db_engine.connect() as conn:
        kept = (
            await conn.execute(
                text(
                    "SELECT payload, created_at IS NOT NULL AS stamped FROM site_requests "
                    "WHERE kind = :kind AND contact_email = :email"
                ),
                {"kind": kind, "email": f"{kind}@example.test"},
            )
        ).one()
    assert tuple(kept) == ({"name": "Ada"}, True)


@pytest.mark.parametrize(
    ("kind", "payload", "email", "broken"),
    [
        ("survey", "{}", "a@example.test", "kind_is_known"),
        ("partner", "[]", "a@example.test", "payload_is_object"),
        ("partner", "{}", "A@example.test", "contact_email_is_lowercase"),
    ],
)
async def test_a_malformed_row_is_refused(
    db_engine: AsyncEngine, kind: str, payload: str, email: str, broken: str
) -> None:
    with pytest.raises(IntegrityError, match=broken):
        await store(db_engine, kind, payload, email)
