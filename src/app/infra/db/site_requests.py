"""Requests from the public site's forms, stored and read back (PRD 36)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import and_, delete, insert, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.emails import normalise_email
from app.domain.enums import SiteRequestKind
from app.domain.site_requests import KEPT_DAYS
from app.infra.db.models import SiteRequest
from app.infra.db.retention import delete_past

__all__ = ["add_site_request", "forget_site_requests", "site_request", "sweep_site_requests"]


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


async def sweep_site_requests(session: AsyncSession, *, now: dt.datetime, dry_run: bool) -> int:
    """Delete every form older than its kind is kept (`KEPT_DAYS`); the count.
    A dry run counts. The caller commits."""
    past = or_(
        *(
            and_(SiteRequest.kind == kind, SiteRequest.created_at < now - dt.timedelta(days=days))
            for kind, days in KEPT_DAYS.items()
        )
    )
    return await delete_past(session, SiteRequest, past, dry_run=dry_run)
