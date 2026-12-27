"""The degree level an abbreviation names, for an entry saved without one (decision 395).

The menu is ``degree_levels.short_forms``, active levels only, as the catalogue
offers it. An abbreviation it does not hold names no level: the entry stays
without one rather than carrying a guess.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.degrees import levels_by_short_form, short_form_key
from app.infra.db.models.education import DegreeLevel, EducationEntry
from app.infra.db.predicates import education_live
from app.infra.db.triggers import timestamps_from_source

__all__ = ["LevelBackfill", "backfill_degree_levels", "degree_level_ids"]


async def degree_level_ids(session: AsyncSession) -> dict[str, UUID]:
    """Each offered short form's `short_form_key` to its level's id."""
    rows = await session.execute(
        select(DegreeLevel.id, DegreeLevel.short_forms).where(DegreeLevel.is_active)
    )
    return levels_by_short_form((level, forms) for level, forms in rows.all())


@dataclass(frozen=True, slots=True)
class LevelBackfill:
    """What a backfill filled, by the level's short name, and the
    abbreviations it could not place."""

    filled: dict[str, int]
    unknown: tuple[str, ...]


async def backfill_degree_levels(session: AsyncSession, *, apply: bool) -> LevelBackfill:
    """Fill the level of every live entry made in this app (never an imported
    one) that has an abbreviation and no level. Does not commit.

    `updated_at` is kept: this is not the person's edit. The trigger hold takes
    an exclusive lock on ``education_entries`` until the caller commits, so with
    ``apply`` it gives up after 3 s rather than queue live traffic behind it.
    """
    levels = await degree_level_ids(session)
    named = await session.execute(select(DegreeLevel.id, DegreeLevel.short_name))
    names: dict[UUID, str] = {level: name for level, name in named.tuples()}  # noqa: C416
    missing = (
        EducationEntry.degree_level_id.is_(None),
        EducationEntry.degree_abbreviation.is_not(None),
        EducationEntry.legacy_bubble_id.is_(None),
        education_live(),
    )
    rows = (
        await session.execute(
            select(EducationEntry.id, EducationEntry.degree_abbreviation).where(*missing)
        )
    ).all()
    found: dict[UUID, UUID] = {}
    unknown: set[str] = set()
    for entry, abbreviation in rows:
        level = levels.get(short_form_key(abbreviation))
        if level is None:
            unknown.add(abbreviation)
        else:
            found[entry] = level
    if apply and found:
        connection = await session.connection()
        await connection.execute(text("SET LOCAL lock_timeout = '3s'"))
        async with timestamps_from_source(connection, "education_entries"):
            for entry, level in found.items():
                await session.execute(
                    update(EducationEntry)
                    .where(EducationEntry.id == entry, *missing)
                    .values(degree_level_id=level)
                )
    return LevelBackfill(
        filled=dict(Counter(names[level] for level in found.values())),
        unknown=tuple(sorted(unknown)),
    )
