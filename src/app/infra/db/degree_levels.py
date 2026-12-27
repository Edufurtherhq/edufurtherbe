"""The degree level an abbreviation names, for an entry saved without one (decision 395).

The menu is ``degree_levels.short_forms``, active levels only, as the catalogue
offers it. An abbreviation it does not hold names no level: the entry stays
without one rather than carrying a guess.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.degrees import index_short_forms, level_named
from app.domain.institutions import NameIndex
from app.infra.db.models.education import DegreeLevel, EducationEntry
from app.infra.db.predicates import education_live
from app.infra.db.triggers import timestamps_kept_live

__all__ = ["LevelBackfill", "backfill_degree_levels", "short_form_index"]


async def short_form_index(session: AsyncSession) -> NameIndex[UUID]:
    """The active levels' short forms, for `domain.degrees.level_named`."""
    rows = await session.execute(
        select(DegreeLevel.id, DegreeLevel.short_forms).where(DegreeLevel.is_active)
    )
    return index_short_forms((level, forms) for level, forms in rows.all())


@dataclass(frozen=True, slots=True)
class LevelBackfill:
    """What a backfill filled, by the level's short name, and the
    abbreviations it could not place."""

    filled: dict[str, int]
    unknown: tuple[str, ...]


async def _unfilled(session: AsyncSession) -> tuple[dict[UUID, UUID], tuple[str, ...]]:
    """Each entry to fill and its level, and the abbreviations naming none.

    Live entries made in this app (never an imported one) with an abbreviation
    and no level.
    """
    index = await short_form_index(session)
    rows = await session.execute(
        select(EducationEntry.id, EducationEntry.degree_abbreviation).where(
            EducationEntry.degree_level_id.is_(None),
            EducationEntry.degree_abbreviation.is_not(None),
            EducationEntry.legacy_bubble_id.is_(None),
            education_live(),
        )
    )
    found: dict[UUID, UUID] = {}
    unknown: set[str] = set()
    for entry, abbreviation in rows.all():
        level = level_named(abbreviation, index)
        if level is None:
            unknown.add(abbreviation)
        else:
            found[entry] = level
    return found, tuple(sorted(unknown))


async def backfill_degree_levels(session: AsyncSession, *, apply: bool) -> LevelBackfill:
    """Fill the level of every entry `_unfilled` finds. Does not commit.

    `updated_at` is kept: this is not the person's edit. With ``apply`` the rows
    are read inside the hold, so none can change before it is written.
    """
    if apply:
        async with timestamps_kept_live(await session.connection(), "education_entries"):
            found, unknown = await _unfilled(session)
            for entry, level in found.items():
                await session.execute(
                    update(EducationEntry)
                    .where(EducationEntry.id == entry)
                    .values(degree_level_id=level)
                )
    else:
        found, unknown = await _unfilled(session)
    names = {
        row.id: row.short_name
        for row in await session.execute(select(DegreeLevel.id, DegreeLevel.short_name))
    }
    return LevelBackfill(
        filled=dict(Counter(names[level] for level in found.values())), unknown=unknown
    )
