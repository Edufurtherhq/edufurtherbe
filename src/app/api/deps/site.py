"""The public site's reads, `/api/v1/site` (PRD 36).

One budget for every read, spent first: the pages are the same for everyone and
kept, so the site's server needs very few, and a flood costs no database work.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps.core import SessionDep
from app.api.deps.public_pages import KeptPage, KeptPages, within_public_budget
from app.api.schemas.site import SiteStatsRead
from app.infra.db.site_stats import site_stats

__all__ = ["SITE_PAGE_SECONDS", "SITE_READS_PER_MINUTE", "SiteStatsDep"]

#: How long a page is kept, here and by any cache on the way.
SITE_PAGE_SECONDS = 600
#: Every read of the site's pages one worker process answers in any minute,
#: every caller together. Past it, `429` with `Retry-After`.
SITE_READS_PER_MINUTE = 600


def _now() -> datetime:
    return datetime.now(UTC)


async def stats_page(request: Request, session: SessionDep) -> KeptPage[SiteStatsRead]:
    """The platform's numbers, counted at most once in `SITE_PAGE_SECONDS`."""
    within_public_budget(request.app.state.site_reads_budget, "public site reads")

    async def build() -> SiteStatsRead:
        return SiteStatsRead.model_validate(await site_stats(session, _now()))

    pages: KeptPages = request.app.state.site_pages
    return await pages.page(("stats",), build, clock=_now, seconds=SITE_PAGE_SECONDS)


SiteStatsDep = Annotated[KeptPage[SiteStatsRead], Depends(stats_page)]
