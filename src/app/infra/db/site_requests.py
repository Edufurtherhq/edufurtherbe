"""Requests from the public site's forms, stored and read back (PRD 36)."""

from __future__ import annotations

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import delete, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.emails import normalise_email
from app.domain.enums import SiteRequestKind
from app.infra.db.models import SiteRequest

__all__ = ["add_site_request", "forget_site_requests", "site_request"]


async def add_site_request(
    session: AsyncSession,
    *,
    kind: SiteRequestKind,
    payload: Mapping[str, object],
    contact_email: str,
) -> UUID:
    """Store one checked form. Does not commit."""
    return (
        await session.execute(
            insert(SiteRequest)
            .values(kind=kind, payload=dict(payload), contact_email=contact_email)
            .returning(SiteRequest.id)
        )
    ).scalar_one()


async def site_request(
    session: AsyncSession, request_id: UUID
) -> tuple[SiteRequestKind, dict[str, object]] | None:
    """One stored form's kind and answers, or ``None`` once it is deleted."""
    found = (
        await session.execute(
            select(SiteRequest.kind, SiteRequest.payload).where(SiteRequest.id == request_id)
        )
    ).one_or_none()
    return None if found is None else (found.kind, found.payload)


async def forget_site_requests(session: AsyncSession, email: str) -> None:
    """Delete everything this address sent, and every nomination naming it, for
    an account purged. Does not commit."""
    address = normalise_email(email)
    await session.execute(
        delete(SiteRequest).where(
            or_(
                SiteRequest.contact_email == address,
                SiteRequest.payload["nominee_email"].astext == address,
            )
        )
    )
