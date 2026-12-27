"""What the public site shows about the platform (PRD 36)."""

from __future__ import annotations

from fastapi import APIRouter, Response

from app.api.deps import SiteStatsDep
from app.api.errors import rate_limited
from app.api.schemas.site import SiteStatsRead

router = APIRouter(prefix="/api/v1/site", tags=["public"])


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
    responses={**rate_limited("too many reads of the site's pages this minute.")},
)
async def read_site_stats(stats: SiteStatsDep, response: Response) -> SiteStatsRead:
    return stats.sent(response)
