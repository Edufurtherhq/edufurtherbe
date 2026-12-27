"""The public site's reads, `/api/v1/site` (PRD 36).

One budget for every read, spent first: the pages are the same for everyone and
kept, so the site's server needs very few, and a flood costs no database work.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Depends, Request

from app.api.deps.core import SessionDep, within_window
from app.api.deps.public_pages import KeptPage, kept_page
from app.api.schemas.site import SiteStatsRead
from app.infra.db.site_stats import site_stats

__all__ = ["SITE_PAGE_SECONDS", "SITE_READS_PER_MINUTE", "SiteStatsDep"]

logger = logging.getLogger(__name__)

#: How long a page is kept, here and by any cache on the way.
SITE_PAGE_SECONDS = 600
#: Every read of the site's pages one worker process answers in any minute,
#: every caller together. Past it, `429` with `Retry-After`.
SITE_READS_PER_MINUTE = 600


def within_site_budget(request: Request) -> None:
    within_window(
        request.app.state.site_reads_budget,
        "too many requests; try again shortly",
        on_first_refusal=lambda: logger.warning(
            "public site reads over their budget; refusing until it frees"
        ),
    )


async def stats_page(request: Request, session: SessionDep) -> KeptPage[SiteStatsRead]:
    """The platform's numbers, counted at most once in `SITE_PAGE_SECONDS`."""
    within_site_budget(request)
    now = datetime.now(UTC)

    async def build() -> SiteStatsRead:
        return SiteStatsRead.model_validate(await site_stats(session, now))

    return await kept_page(
        request.app.state.site_cache, ("stats",), build, now=now, seconds=SITE_PAGE_SECONDS
    )


SiteStatsDep = Annotated[KeptPage[SiteStatsRead], Depends(stats_page)]
