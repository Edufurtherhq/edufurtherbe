"""The platform's numbers for the public site (PRD 36, B1).

**Every number reuses a rule the app already has**, so the site, the wraps and
the analytics cannot disagree: a held session is `wrap_figures.counted`, its
minutes `counted_minutes`, the countries `wrap_platform.mentee_countries`, the
rating the analytics' `average_rating`, and a mentor the public may see
`mentor_is_public`. Internal and demo accounts count nowhere. All time, worked
out when asked, and counts only: nobody is named.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.mentor_stats import Window
from app.domain.wrap_figures import rating
from app.infra.db.analytics_scope import counted_user
from app.infra.db.analytics_sessions import average_rating, reviews_written
from app.infra.db.catalogue_store import VISIBLE
from app.infra.db.models.education import EducationEntry, Institution
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.sessions import Session
from app.infra.db.models.user import User
from app.infra.db.predicates import LIVE, education_live
from app.infra.db.public_visibility import mentor_is_public
from app.infra.db.session_stats import held_figures
from app.infra.db.wrap_figures import REVIEWS_SINCE, counted
from app.infra.db.wrap_platform import mentee_countries

__all__ = ["site_stats"]


def _held(*columns: Any) -> Any:
    """``columns`` over every session the wraps count, all time."""
    return (
        select(*columns)
        .select_from(Session)
        .join(User, User.id == Session.mentor_id)
        .where(*counted(None))
    )


def _members() -> Any:
    return select(func.count()).select_from(User).where(LIVE, counted_user(User.id))


def _public_mentors(column: Any) -> Any:
    """``column`` of each mentor's profile a stranger may open."""
    return (
        select(column)
        .select_from(MentorProfile)
        .join(User, User.id == MentorProfile.user_id)
        .where(*mentor_is_public(), counted_user(MentorProfile.user_id))
    )


def _universities() -> Any:
    """Catalogue schools on those profiles, each once, whoever studied there."""
    return (
        select(func.count(Institution.id.distinct()))
        .select_from(EducationEntry)
        .join(Institution, Institution.id == EducationEntry.institution_id)
        .where(
            VISIBLE,
            education_live(),
            EducationEntry.user_id.in_(_public_mentors(MentorProfile.user_id)),
        )
    )


async def site_stats(session: AsyncSession, now: dt.datetime) -> dict[str, Any]:
    """The figures as of ``now``, raw: the site rounds and words them."""
    sessions, minutes, mentees = (
        await session.execute(_held(*held_figures(Session.mentee_id)))
    ).one()
    origins, goals = await mentee_countries(session, _held(Session.mentee_id))
    ever = Window(REVIEWS_SINCE, now)
    members, schools, countries, written, mean = (
        await session.execute(
            select(
                _members().scalar_subquery(),
                _universities().scalar_subquery(),
                _public_mentors(
                    func.count(MentorProfile.primary_study_country_id.distinct())
                ).scalar_subquery(),
                reviews_written(ever),
                average_rating(ever),
            )
        )
    ).one()
    rated = rating(int(written), mean)
    return {
        "community_members": members,
        "mentoring_minutes": minutes,
        "sessions_held": sessions,
        "mentees_helped": mentees,
        "average_rating": None if rated is None else rated.value,
        "rating_count": written,
        "origin_countries": len(origins),
        "goal_countries": len(goals),
        "mentor_universities": schools,
        "mentor_countries": countries,
        "as_of": now,
    }
