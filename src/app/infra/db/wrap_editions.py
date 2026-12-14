"""The team's writes to a year-end wrap edition (decision 379), for
``scripts/wrap_edition.py``: create one, move its status, set a switch, and
take a mentor out or hide scenes for them.

The rules are `domain.wraps`; this module only reads and writes. Each change
**locks the edition row first**, so two runs at once cannot both read the old
flags and lose one switch. Nothing here commits; the caller does.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import WrapAudience, WrapKind, WrapStatus
from app.domain.wraps import WrapRuleError, apply_flag, check_edition, check_move
from app.infra.db.models.user import User
from app.infra.db.models.wraps import MentorWrapOverride, MentorWrapState, WrapEdition

__all__ = [
    "NewEdition",
    "create_edition",
    "edition_by_key",
    "move_status",
    "override_of",
    "overrides",
    "set_flags",
    "set_override",
    "states",
]


@dataclass(frozen=True, slots=True)
class NewEdition:
    key: str
    kind: WrapKind
    year: int
    window_start: dt.datetime
    window_end: dt.datetime
    audience_rule: WrapAudience
    design_version: str


async def edition_by_key(
    session: AsyncSession, key: str, *, lock: bool = False
) -> WrapEdition | None:
    """The edition named ``key``; with ``lock``, its row locked until commit."""
    query = select(WrapEdition).where(WrapEdition.key == key)
    if lock:
        query = query.with_for_update()
    edition: WrapEdition | None = await session.scalar(query)
    return edition


async def overrides(session: AsyncSession, edition: UUID) -> dict[UUID, MentorWrapOverride]:
    """Every per-mentor override of one edition, by mentor."""
    rows = await session.scalars(
        select(MentorWrapOverride).where(MentorWrapOverride.edition_id == edition)
    )
    return {row.mentor_id: row for row in rows}


async def states(session: AsyncSession, edition: UUID) -> dict[UUID, MentorWrapState]:
    """What each mentor has done with their letter in one edition, by mentor."""
    rows = await session.scalars(
        select(MentorWrapState).where(MentorWrapState.edition_id == edition)
    )
    return {row.mentor_id: row for row in rows}


async def override_of(
    session: AsyncSession, edition: UUID, mentor: UUID
) -> MentorWrapOverride | None:
    """One mentor's override of one edition, or ``None``."""
    override: MentorWrapOverride | None = await session.scalar(
        select(MentorWrapOverride).where(
            MentorWrapOverride.edition_id == edition, MentorWrapOverride.mentor_id == mentor
        )
    )
    return override


async def _locked(session: AsyncSession, key: str) -> WrapEdition:
    edition = await edition_by_key(session, key, lock=True)
    if edition is None:
        raise WrapRuleError(f"no edition {key!r}")
    return edition


async def create_edition(session: AsyncSession, new: NewEdition) -> WrapEdition:
    """A draft edition with no switches or words. A key, or a kind and year,
    already taken, or anything else the table would refuse, is refused with
    nothing written; a create racing another for the same key or year is
    refused the same way."""
    check_edition(new.year, new.window_start, new.window_end, new.design_version)
    taken = await session.scalar(
        select(WrapEdition.key).where(
            (WrapEdition.key == new.key)
            | ((WrapEdition.kind == new.kind) & (WrapEdition.year == new.year))
        )
    )
    if taken is not None:
        raise WrapRuleError(f"edition {taken!r} already has that key, or that kind and year")
    edition = WrapEdition(
        key=new.key,
        kind=new.kind,
        year=new.year,
        window_start=new.window_start,
        window_end=new.window_end,
        audience_rule=new.audience_rule,
        design_version=new.design_version,
    )
    try:
        async with session.begin_nested():
            session.add(edition)
    except IntegrityError:
        raise WrapRuleError(
            f"another edition took the key {new.key!r}, or that kind and year, just now"
        ) from None
    await session.refresh(edition)
    return edition


async def move_status(
    session: AsyncSession, key: str, target: WrapStatus, *, now: dt.datetime
) -> WrapEdition:
    """Move the edition to ``target`` if the plan allows it. Going live records
    ``live_at``; the plan reaches live once, so it is never moved after."""
    edition = await _locked(session, key)
    check_move(edition.status, target)
    edition.status = target
    if target is WrapStatus.LIVE:
        edition.live_at = now
    await session.flush()
    return edition


async def set_flags(
    session: AsyncSession, key: str, switches: Iterable[tuple[str, bool | int]]
) -> WrapEdition:
    """Set each parsed switch (`domain.wraps.parse_flag`) on the edition."""
    edition = await _locked(session, key)
    flags = dict(edition.flags)
    for name, value in switches:
        flags = apply_flag(flags, name, value)
    edition.flags = flags
    await session.flush()
    return edition


async def set_override(
    session: AsyncSession,
    key: str,
    mentor_id: UUID,
    *,
    excluded: bool | None = None,
    hide: Iterable[str] = (),
    show: Iterable[str] = (),
    note: str | None = None,
) -> MentorWrapOverride:
    """Take the mentor out of the edition or put them back (``excluded``), hide
    or show scenes for them alone, and note why. What is not given is kept. An
    unknown mentor is refused."""
    both = set(hide) & set(show)
    if both:
        raise WrapRuleError(
            f"a scene cannot be hidden and shown at once: {', '.join(sorted(both))}"
        )
    edition = await _locked(session, key)
    if await session.scalar(select(User.id).where(User.id == mentor_id)) is None:
        raise WrapRuleError(f"no user {mentor_id}")
    current = await session.scalar(
        select(MentorWrapOverride).where(
            MentorWrapOverride.edition_id == edition.id,
            MentorWrapOverride.mentor_id == mentor_id,
        )
    )
    hidden = set(current.hide_scenes if current else ()) | set(hide)
    hidden -= set(show)
    values = {
        "excluded": excluded if excluded is not None else bool(current and current.excluded),
        "hide_scenes": sorted(hidden),
        "note": note if note is not None else (current.note if current else None),
    }
    row = await session.scalar(
        insert(MentorWrapOverride)
        .values(edition_id=edition.id, mentor_id=mentor_id, **values)
        .on_conflict_do_update(
            constraint="uq_mentor_wrap_overrides_mentor_id_edition_id", set_=values
        )
        .returning(MentorWrapOverride)
    )
    assert row is not None  # noqa: S101 - RETURNING always yields the row
    return row
