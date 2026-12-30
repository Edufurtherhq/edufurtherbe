"""What the public site shows about the platform (PRD 36)."""

from __future__ import annotations

from fastapi import APIRouter, Response

from app.api.deps import SiteReviewsDep, SiteStatsDep
from app.api.deps.site import (
    DEFAULT_SITE_REVIEWS,
    MAX_SITE_REVIEWS,
    SITE_QUOTE_LENGTH,
    SITE_QUOTE_MIN_VALUE,
)
from app.api.errors import limit_refused, rate_limited
from app.api.schemas.common import Page
from app.api.schemas.site import SiteReviewRead, SiteStatsRead

router = APIRouter(prefix="/api/v1/site", tags=["public"])

_SHORTEST, _LONGEST = SITE_QUOTE_LENGTH
_LIMITED = rate_limited("too many reads of the site's pages this minute.")


@router.get(
    "/stats",
    response_model=SiteStatsRead,
    summary="The platform's numbers",
    description=(
        "The platform's all-time numbers, for the public site.\n\n"
        "**Public**, no token, and the same answer for everyone. Counts only: "
        "nobody is named. Internal and demo accounts count nowhere. A held "
        "session is one that was completed, as on every profile.\n\n"
        "Counted at most every ten minutes, at `as_of`; `Cache-Control: public, "
        "max-age=` says the time this answer has left."
    ),
    responses={**_LIMITED},
)
async def read_site_stats(stats: SiteStatsDep, response: Response) -> SiteStatsRead:
    return stats.sent(response)


@router.get(
    "/reviews",
    response_model=Page[SiteReviewRead],
    summary="Reviews to quote",
    description=(
        "Mentors' newest published reviews that read well as a quote, for the "
        "public site.\n\n"
        "**Public**, no token, and the same answer for everyone. Only reviews "
        f"rated {SITE_QUOTE_MIN_VALUE} or more out of 5, of {_SHORTEST} to {_LONGEST} "
        "characters, about a mentor whose profile is "
        "public, by somebody who still has an account. The author is a first "
        "name and at most an initial.\n\n"
        "A review withdrawn, or a mentor who stops being public, is gone within "
        "ten minutes; `Cache-Control: public, max-age=` says the time this "
        "answer has left.\n\n"
        f"`limit` is {DEFAULT_SITE_REVIEWS} by default, 1 to {MAX_SITE_REVIEWS}. "
        "`next_cursor` is always `null`; an empty `data` is a real answer."
    ),
    responses={**_LIMITED, **limit_refused(MAX_SITE_REVIEWS)},
)
async def read_site_reviews(reviews: SiteReviewsDep, response: Response) -> Page[SiteReviewRead]:
    return Page(data=reviews.sent(response), next_cursor=None)
