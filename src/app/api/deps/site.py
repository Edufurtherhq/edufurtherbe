"""The public site's reads and forms, `/api/v1/site` (PRD 36).

One budget for every read, spent first: the pages are the same for everyone and
kept, so the site's server needs very few, and a flood costs no database work.
"""

from __future__ import annotations

import time
from typing import Annotated

from fastapi import Depends, Query, Request

from app.api.deps.core import NO_SUCH_ENDPOINT, SessionDep, _configured, within_window
from app.api.deps.link_tracking import client_address
from app.api.deps.public_pages import KeptPage, KeptPages, now, within_public_budget
from app.api.schemas.site import SiteRequestWrite, SiteReviewRead, SiteStatsRead
from app.core.errors import NotFoundError
from app.domain.notifications import Notification
from app.domain.rate_limits import SlidingWindow
from app.infra.db.outbox import SITE_REQUEST, enqueue_to_inbox
from app.infra.db.site_requests import add_site_request
from app.infra.db.site_reviews import SITE_QUOTE_LENGTH, SITE_QUOTE_MIN_VALUE, site_reviews
from app.infra.db.site_stats import site_stats

__all__ = [
    "DEFAULT_SITE_REVIEWS",
    "MAX_SITE_REVIEWS",
    "SITE_PAGE_SECONDS",
    "SITE_QUOTE_LENGTH",
    "SITE_QUOTE_MIN_VALUE",
    "SITE_READS_PER_MINUTE",
    "SITE_REQUESTS_PER_DAY",
    "SITE_REQUESTS_PER_HOUR",
    "SITE_REQUESTS_TOGETHER_PER_HOUR",
    "SITE_REQUEST_KEYS",
    "SiteReviewsDep",
    "SiteStatsDep",
    "site_request_sent",
    "site_requests_on",
]

#: How long a page is kept, here and by any cache on the way.
SITE_PAGE_SECONDS = 600
#: Every read of the site's pages one worker process answers in any minute,
#: every caller together. Past it, `429` with `Retry-After`.
SITE_READS_PER_MINUTE = 600
#: Forms one address may send, and every address together, per worker process.
#: The last bounds what a flood from many addresses can store and email.
SITE_REQUESTS_PER_HOUR = 5
SITE_REQUESTS_PER_DAY = 20
SITE_REQUESTS_TOGETHER_PER_HOUR = 60
#: Addresses remembered at once; the least recently seen is forgotten first.
SITE_REQUEST_KEYS = 10_000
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


def site_requests_on(request: Request) -> None:
    """`404` while the forms are switched off, whatever the form holds. (A body
    that is not JSON at all is refused before any dependency runs.)"""
    if not _configured(request).site_requests_enabled:
        raise NotFoundError(NO_SUCH_ENDPOINT)


async def site_request_sent(request: Request, body: SiteRequestWrite, session: SessionDep) -> None:
    """Store one form and queue its email together, so neither exists alone.

    A filled hidden field is a robot's: answered like any other, kept nowhere.
    Limits are spent only on a form that is stored: a mistake corrected costs
    nothing, and neither does a refusal, whichever limit made it.
    """
    if body.website:
        return
    address = client_address(request)
    refusal = "too many requests from this address; try again later"
    state = request.app.state
    hour = state.site_request_hours.window(address)
    day = state.site_request_days.window(address)
    everyone: SlidingWindow = state.site_requests_budget
    # A full limit goes first, so it refuses before any other is spent.
    at = time.monotonic()
    for limit in sorted((hour, day, everyone), key=lambda window: window.wait(at) <= 0):
        if limit is everyone:
            within_public_budget(everyone, "site requests")
        else:
            within_window(limit, refusal)
    request_id = await add_site_request(
        session, kind=body.kind, payload=body.answers(), contact_email=body.contact_email
    )
    await enqueue_to_inbox(
        session,
        Notification.SITE_REQUEST_RECEIVED,
        entity_type=SITE_REQUEST,
        entity_id=request_id,
    )
    await session.commit()
