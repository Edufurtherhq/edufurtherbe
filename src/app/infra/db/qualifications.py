"""Which single education entry represents a person, as a lateral.

Extracted from `mentor_search_store` when a second caller appeared: a review on
a mentor's profile shows the *reviewer's* institution, and "which institution"
has to mean the same thing for a mentee as it does for a mentor. Two copies of
the ordering rule would drift, and the one that drifts is the one with fewer
tests — which is the new one.

`predicates.py` is the precedent for the move and states the rule it follows:
this module exists because a second store now needs it, which is the
extract-on-the-second-occurrence case non-negotiable #8 names.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select

from app.infra.db.models.education import DegreeLevel, EducationEntry, Institution
from app.infra.db.models.reference import Country

__all__ = ["top_qualification"]

#: Aliased so a lateral can name its columns without colliding with any other
#: join to the same catalogue in the outer query.
_DEGREE_LEVEL = DegreeLevel.__table__.alias("degree_level")
_INSTITUTION_COUNTRY = Country.__table__.alias("institution_country")


def top_qualification(user: Any, name: str = "top_qualification") -> Any:
    """The one education entry that represents ``user``, as a lateral.

    **Highest level first, then the later end date, then the id.** Not
    `is_most_recent`: a card names the person's top qualification, not their
    latest, and the tick is blank on nearly every migrated profile (D98). The
    tick orders the profile's education list instead (`list_education`, owner,
    15 Dec).

    **The correlation is a parameter**, because the two callers point it at
    different people: a search card at the mentor it is describing, a review at
    the mentee who wrote it. Closing over one would have meant copying the rest.

    **Level outranks recency** because the card is a credibility signal. A mentor
    who takes a second bachelor's after a doctorate is still a doctor, and
    ordering by date alone would quietly demote them.

    A lateral rather than a join with a `DISTINCT ON`: this returns exactly one
    row by construction, so it cannot multiply the page however many entries a
    user has, and the limit is visible at the point it applies.
    """
    return (
        select(
            func.coalesce(EducationEntry.degree_abbreviation, _DEGREE_LEVEL.c.short_name).label(
                "degree"
            ),
            EducationEntry.study_course.label("study_course"),
            # ADR 0008 point 5: the registry is allowed to be incomplete, so what
            # the user typed is always kept and the link is opportunistic.
            func.coalesce(Institution.name, EducationEntry.school_name_raw).label("institution"),
            # The matched institution's country; null for a school nothing matched.
            _INSTITUTION_COUNTRY.c.display_name.label("institution_country"),
            # The catalogue row itself, null for a typed name: the schools strip
            # (decision 307) counts only catalogue schools, never a raw name.
            Institution.id.label("institution_id"),
            # The entry's level itself, for mentor matching (decision 265): the
            # highest level first is exactly "the mentor's highest degree".
            _DEGREE_LEVEL.c.id.label("degree_level_id"),
            _DEGREE_LEVEL.c.display_name.label("degree_level_label"),
            _DEGREE_LEVEL.c.sort_order.label("degree_level_rank"),
        )
        .select_from(EducationEntry)
        .outerjoin(Institution, Institution.id == EducationEntry.institution_id)
        .outerjoin(_INSTITUTION_COUNTRY, _INSTITUTION_COUNTRY.c.id == Institution.country_id)
        .outerjoin(_DEGREE_LEVEL, _DEGREE_LEVEL.c.id == EducationEntry.degree_level_id)
        .where(
            EducationEntry.user_id == user,
            EducationEntry.deleted_at.is_(None),
        )
        .order_by(
            _DEGREE_LEVEL.c.sort_order.desc().nullslast(),
            EducationEntry.date_end.desc().nullslast(),
            EducationEntry.id.desc(),
        )
        .limit(1)
        .lateral(name)
    )
