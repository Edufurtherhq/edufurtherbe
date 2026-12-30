"""The public site's reads, `/api/v1/site` (PRD 36).

One budget for every read, spent first: the pages are the same for everyone and
kept, so the site's server needs very few, and a flood costs no database work.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Query, Request

from app.api.deps.core import SessionDep, _configured
from app.api.deps.public_pages import KeptPage, KeptPages, now, within_public_budget
from app.api.schemas.site import SiteReviewRead, SiteStatsRead
from app.infra.db.site_reviews import SITE_QUOTE_LENGTH, SITE_QUOTE_MIN_VALUE, site_reviews
from app.infra.db.site_stats import site_stats

__all__ = [
    "DEFAULT_SITE_REVIEWS",
    "MAX_SITE_REVIEWS",
    "SITE_PAGE_SECONDS",
    "SITE_QUOTE_LENGTH",
    "SITE_QUOTE_MIN_VALUE",
    "SITE_READS_PER_MINUTE",
    "SiteReviewsDep",
    "SiteStatsDep",
]

#: How long a page is kept, here and by any cache on the way.
SITE_PAGE_SECONDS = 600
#: Every read of the site's pages one worker process answers in any minute,
#: every caller together. Past it, `429` with `Retry-After`.
SITE_READS_PER_MINUTE = 600
#: How many quotes `/site/reviews` answers with, and the most it will.
DEFAULT_SITE_REVIEWS = 24
MAX_SITE_REVIEWS = 40


async def stats_page(request: Request, session: SessionDep) -> KeptPage[SiteStatsRead]:
    """The platform's numbers, counted at most once in `SITE_PAGE_SECONDS`."""
    within_public_budget(request.app.state.site_reads_budget, "public site reads")

    async def build() -> SiteStatsRead:
        return SiteStatsRead.model_validate(await site_stats(session, now()))

    pages: KeptPages = request.app.state.site_pages
    return await pages.page(("stats",), build, seconds=SITE_PAGE_SECONDS)


SiteStatsDep = Annotated[KeptPage[SiteStatsRead], Depends(stats_page)]


async def reviews_page(
    request: Request,
    session: SessionDep,
    limit: Annotated[
        int, Query(ge=1, le=MAX_SITE_REVIEWS, description="How many quotes, newest first.")
    ] = DEFAULT_SITE_REVIEWS,
) -> KeptPage[list[SiteReviewRead]]:
    """The newest quotes. The longest page is what is kept, and a shorter one is
    cut from it, so every ``limit`` costs one read between them."""
    within_public_budget(request.app.state.site_reads_budget, "public site reads")

    async def build() -> list[SiteReviewRead]:
        rows = await site_reviews(
            session,
            limit=MAX_SITE_REVIEWS,
            hidden=_configured(request).site_review_hidden_ids,
        )
        return [SiteReviewRead.from_row(row) for row in rows]

    pages: KeptPages = request.app.state.site_pages
    kept = await pages.page(("reviews",), build, seconds=SITE_PAGE_SECONDS)
    return KeptPage(kept.page[:limit], kept.max_age)


SiteReviewsDep = Annotated[KeptPage[list[SiteReviewRead]], Depends(reviews_page)]
