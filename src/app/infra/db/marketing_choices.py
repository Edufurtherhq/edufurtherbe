"""Each address's latest marketing email choice, and applying it in Emailit
(decisions 381 and 382).

One statement decides whether a choice is news: it is recorded only when no
choice is held for the address or the held one is older (on a tie, an
unsubscribe wins). Two deliveries racing for one address serialise on the
unique hash, and the row stays locked until Emailit has been told, so Emailit
hears choices in the order they were made.
"""

import asyncio
import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import and_, delete, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import MarketingChoice
from app.domain.marketing_consent import Choice, address_hash
from app.infra.clients.emailit_audiences import AudiencesPort
from app.infra.db.models.marketing import MarketingChoiceRecord

__all__ = ["Applied", "apply_choices", "forget_choice", "record_if_latest", "unsubscribed"]


@dataclass(slots=True)
class Applied:
    """What one delivery changed: ``stopped`` and ``resumed`` the people whose
    marketing Emailit turned off or on; ``outdated`` choices older than one
    already applied; ``untimed`` resubscribes with no readable time, never
    applied."""

    stopped: int = 0
    resumed: int = 0
    outdated: int = 0
    untimed: int = 0


async def apply_choices(
    session: AsyncSession,
    provider: AudiencesPort,
    choices: Iterable[Choice],
    *,
    now: dt.datetime,
) -> Applied:
    """Apply each choice that is the latest for its address, in order.

    Each is recorded, then sent to Emailit, then committed. **A failure that
    may pass rolls its record back and raises**, so Emailit's retry of the
    delivery finds the choice still news and applies it; the choices before it
    are committed, and a retry finds them already applied. **Only a change
    Emailit made is kept**: an address it holds no contact for, or refuses for
    good, leaves no row, so nothing outlives a purged contact.

    No time is later than ``now``: a clock ahead of ours cannot make a choice
    outrank the unsubscribes after it. An unsubscribe with no readable time is
    taken as made ``now`` (stopping is always the safe side); a resubscribe
    with none is skipped.
    """
    applied = Applied()
    for choice in choices:
        if choice.at is None and choice.choice is MarketingChoice.RESUBSCRIBED:
            applied.untimed += 1
            continue
        at = now if choice.at is None else min(choice.at, now)
        if not await record_if_latest(session, choice.email, choice.choice, at):
            applied.outdated += 1
            await session.rollback()
            continue
        try:
            if choice.choice is MarketingChoice.RESUBSCRIBED:
                changed = await asyncio.to_thread(provider.resume_marketing, choice.email)
                applied.resumed += changed
            else:
                changed = await asyncio.to_thread(provider.stop_marketing, choice.email)
                applied.stopped += changed
        except BaseException:
            await session.rollback()
            raise
        if changed:
            await session.commit()
        else:
            await session.rollback()
    return applied


async def record_if_latest(
    session: AsyncSession, email: str, choice: MarketingChoice, at: dt.datetime
) -> bool:
    """Record ``choice`` made at ``at``; ``True`` only if it is later than the
    last choice held for the address (or none is held), or an unsubscribe at
    the same time as a held resubscribe. A replay of the same event, or an
    older one, changes nothing and returns ``False``. Does not commit."""
    record = MarketingChoiceRecord
    statement = insert(record).values(address_hash=address_hash(email), choice=choice, chosen_at=at)
    upsert = statement.on_conflict_do_update(
        index_elements=[record.address_hash],
        set_={"choice": statement.excluded.choice, "chosen_at": statement.excluded.chosen_at},
        where=or_(
            record.chosen_at < statement.excluded.chosen_at,
            and_(
                record.chosen_at == statement.excluded.chosen_at,
                record.choice == MarketingChoice.RESUBSCRIBED,
                statement.excluded.choice == MarketingChoice.UNSUBSCRIBED,
            ),
        ),
    ).returning(record.id)
    return (await session.execute(upsert)).first() is not None


async def forget_choice(session: AsyncSession, email: str) -> None:
    """Delete the address's choice, for an account purged with its contact.
    Does not commit."""
    await session.execute(
        delete(MarketingChoiceRecord).where(
            MarketingChoiceRecord.address_hash == address_hash(email)
        )
    )


async def unsubscribed(session: AsyncSession, emails: Iterable[str]) -> set[str]:
    """Those of ``emails`` whose latest marketing choice is an unsubscribe
    (decision 381), as given: the one test every marketing email reads."""
    by_hash = {address_hash(email): email for email in emails}
    if not by_hash:
        return set()
    held = await session.scalars(
        select(MarketingChoiceRecord.address_hash).where(
            MarketingChoiceRecord.address_hash.in_(by_hash),
            MarketingChoiceRecord.choice == MarketingChoice.UNSUBSCRIBED,
        )
    )
    return {by_hash[bytes(digest)] for digest in held}
