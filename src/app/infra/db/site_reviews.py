"""The reviews the public site quotes (PRD 36, B2).

A published review of a mentor the public can open, by somebody still here,
rated 4 or 5 and short enough to quote whole. What anyone may know about its
author is `review_authors`' answer, and what it was about is `review_topics`'.
A review withdrawn by moderation, a deleted author and a hidden mentor each
take their quotes with them at the next read.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Any
from uuid import UUID

from sqlalchemy import func, not_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.infra.db.analytics_scope import counted_public_mentor, counted_user
from app.infra.db.models.mentoring import MentorProfile
from app.infra.db.models.reviews import Review
from app.infra.db.models.user import User
from app.infra.db.predicates import blank
from app.infra.db.public_visibility import mentors_where
from app.infra.db.qualifications import top_qualification
from app.infra.db.review_authors import author_columns, with_author
from app.infra.db.review_stats import published, review_value, words_between
from app.infra.db.review_topics import offerings_column, with_topic

__all__ = ["SITE_QUOTE_LENGTH", "SITE_QUOTE_MIN_VALUE", "site_reviews"]

#: Long enough to say something, short enough to show whole.
SITE_QUOTE_LENGTH = (40, 320)
SITE_QUOTE_MIN_VALUE = 4

_MENTOR = aliased(User, name="mentor")
_MENTOR_SCHOOL = top_qualification(_MENTOR.id, name="mentor_qualification")


async def site_reviews(
    session: AsyncSession, *, limit: int, hidden: Collection[UUID]
) -> list[dict[str, Any]]:
    """The newest ``limit`` quotes, leaving out the ids ``hidden`` names."""
    rows = await session.execute(
        with_topic(
            with_author(
                select(
                    Review.id,
                    func.btrim(Review.public_review).label("quote"),
                    *author_columns(),
                    _MENTOR.first_name.label("mentor_first_name"),
                    _MENTOR.slug.label("mentor_handle"),
                    _MENTOR_SCHOOL.c.institution.label("mentor_institution"),
                    offerings_column(),
                )
                .select_from(Review)
                .join(_MENTOR, _MENTOR.id == Review.reviewed_for)
                .outerjoin(_MENTOR_SCHOOL, true())
            )
        )
        .where(
            published(Review.reviewed_for),
            Review.reviewed_for.in_(mentors_where(MentorProfile.user_id, *counted_public_mentor())),
            counted_user(Review.reviewed_by),
            # A deleted author's name is null here, so this leaves them out too.
            not_(blank(User.first_name)),
            not_(blank(_MENTOR.first_name)),
            _MENTOR.slug.is_not(None),
            review_value() >= SITE_QUOTE_MIN_VALUE,
            words_between(SITE_QUOTE_LENGTH),
            Review.id.not_in(hidden),
        )
        .order_by(Review.created_at.desc(), Review.id.desc())
        .limit(limit)
    )
    return [dict(row) for row in rows.mappings()]
