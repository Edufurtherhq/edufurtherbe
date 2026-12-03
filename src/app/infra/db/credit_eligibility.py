"""What a user has done, as their credit level reads it (decision 308).

**Measured here once, judged once in ``domain.credits.level_allowance``.** The
1st's grant, the mid-month top-up and the ``/me`` card all ask the same
question; three hand-rolled ``EXISTS`` sets would be the duplication
non-negotiable #8 names, and the card could then say a level the grant does not
pay.

Each fact is a mentee's: credits buy sessions, and a user with no mentee goal
books none. Written as *has a goal* rather than *is not a mentor* (settled
decision 15), so a dual-role user is both.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.credits import LevelFacts
from app.infra.db.models.referrals import Referral, ReferralUnlock
from app.infra.db.models.user import User
from app.infra.db.predicates import LIVE, has_mentee_goal, onboarded
from app.infra.db.session_stats import has_attended

__all__ = ["NO_FACTS", "level_candidates", "level_facts"]

#: A user the facts query did not return — deleted, or not a user at all. Level 0.
NO_FACTS = LevelFacts(onboarded=False, invited=False, unlocked=False, attended=False)

_MENTEE = has_mentee_goal(User.id)

_ONBOARDED = and_(_MENTEE, onboarded(User.id))

#: An invite of theirs qualified: its invitee finished onboarding.
_INVITED = exists(
    select(Referral.id).where(Referral.referrer_id == User.id, Referral.qualified_at.is_not(None))
)

#: They attended a session as its mentee, whether or not the mentor came
#: (decision 370): `has_attended`, the unlock's own *attended*, so the level
#: and the unlock read one rule.
_ATTENDED = has_attended(User.id)

#: The unlock (decision 295), or a grandfathered one from the migration.
_UNLOCKED = and_(
    _MENTEE, exists(select(ReferralUnlock.id).where(ReferralUnlock.user_id == User.id))
)


def level_candidates() -> tuple[Any, ...]:
    """WHERE clauses over ``User`` for everybody whose level may be above 0:
    alive, and onboarded or unlocked. What the 1st's grant iterates."""
    return (LIVE, or_(_ONBOARDED, _UNLOCKED))


async def level_facts(session: AsyncSession, user_ids: Collection[UUID]) -> dict[UUID, LevelFacts]:
    """The facts for each live user named. A user missing from the result —
    deleted, or unknown — is at level 0 (:data:`NO_FACTS`)."""
    if not user_ids:
        return {}
    rows = await session.execute(
        select(
            User.id,
            _ONBOARDED.label("onboarded"),
            _INVITED.label("invited"),
            _UNLOCKED.label("unlocked"),
            _ATTENDED.label("attended"),
        ).where(User.id.in_(list(user_ids)), LIVE)
    )
    return {
        row.id: LevelFacts(
            onboarded=bool(row.onboarded),
            invited=bool(row.invited),
            unlocked=bool(row.unlocked),
            attended=bool(row.attended),
        )
        for row in rows
    }
