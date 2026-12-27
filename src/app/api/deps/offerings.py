"""`?offering=`, read once for every list that filters by service offering.

Explore (`GET /mentors`) and a mentor's reviews (`GET /mentors/{handle}/reviews`)
take the same slugs with the same rules (decisions 174 and 282), so the bound
and the check live here rather than in either area's module.
"""

from __future__ import annotations

from functools import partial

from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps.filters import checked_filter
from app.infra.db.offerings import live_offering_slugs

#: An input bound, not the taxonomy's size: #53 closes the list at six, and a
#: second copy of that number here would be the one that drifts.
MAX_OFFERING_FILTERS = 10


async def live_slugs(session: AsyncSession, offering: list[str] | None) -> list[str]:
    """`?offering=` as `checked_filter` reads it, for every list that takes it
    (decision 174, widened by 282). Retired counts as unknown, for the reason
    `offerings.live_offering()` gives."""
    return await checked_filter(offering, partial(live_offering_slugs, session), "offering")
