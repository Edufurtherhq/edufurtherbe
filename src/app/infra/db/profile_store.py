"""Reading a user's own attributes: education, goals, awards, mentor profile.

**Every statement here is already scoped to one user before it runs.** The caller
passes a `user_id` that `api.deps.get_target_user` has resolved — a row it could
not find is a caller who may not read it — so nothing in this module decides
authorization, and nothing in this module may be called with an unchecked id.

SOFT DELETES
============
``education_entries``, ``user_awards`` and ``mentor_profiles`` all carry
``deleted_at``; ``mentee_goals`` does not. Every read of the first three excludes
deleted rows, and `test_profile_store_soft_deletes` derives which tables need
that from the metadata rather than from a list somebody maintains — because
this rule has now been missed twice in this repository, once on `users` across
five statements and once here on `user_awards`.

THE INSTITUTION JOIN CARRIES NO STATUS FILTER, DELIBERATELY
===========================================================
``catalogue_store.VISIBLE`` excludes `pending_review` and merged rows from
*search*, so nobody selects an unvetted duplicate. Copying that predicate into
this join would blank the school on the profile of the very person who created
it — the one user for whom that row is real and who is waiting on the review.
Search decides what may be *offered*; reading an entity follows the foreign key.

That is the single most copy-able mistake in this PR, which is why it is written
here rather than left to be inferred from the absence of a `WHERE` clause.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import Select, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.enums import ApprovalStatus, MentorStatusType
from app.infra.db.guide_countries import guide_countries_of
from app.infra.db.mentor_listing import own_pause, paused_by_mentor
from app.infra.db.models.education import DegreeLevel, EducationEntry, Institution
from app.infra.db.models.mentoring import (
    MenteeGoal,
    MenteeGoalCountry,
    MenteeGoalNeed,
    MenteeGoalSchool,
    MentorProfile,
    MentorStatusEvent,
    ServiceOffering,
)
from app.infra.db.models.reference import Country, Language
from app.infra.db.models.scholarships import ScholarshipProgram, UserAward
from app.infra.db.models.user import UserLanguage
from app.infra.db.offerings import offerings_for
from app.infra.db.predicates import education_of, own_profile
from app.infra.db.session_type_limit import effective_limit

#: The institution columns an embedded reference carries, matching what
#: `catalogue_store` projects — so `InstitutionRead.from_row` builds the same
#: shape whether the row came from search or from an education entry.
_INSTITUTION_REF = (
    Institution.id.label("institution_id"),
    Institution.name.label("institution_name"),
    Institution.web_page.label("institution_web_page"),
    Country.code.label("country_code"),
    Country.display_name.label("country_name"),
)


def _education_statement(user_id: UUID) -> Select[Any]:
    return (
        select(
            EducationEntry.id,
            EducationEntry.school_name_raw,
            EducationEntry.degree_category,
            EducationEntry.study_course,
            EducationEntry.study_program,
            EducationEntry.date_start,
            EducationEntry.date_end,
            EducationEntry.is_most_recent,
            EducationEntry.degree_abbreviation,
            DegreeLevel.id.label("degree_level_ref_id"),
            DegreeLevel.slug.label("degree_level_slug"),
            DegreeLevel.display_name.label("degree_level_name"),
            DegreeLevel.short_name.label("degree_level_short_name"),
            *_INSTITUTION_REF,
        )
        # Outer joins throughout: an entry with no matched institution and no
        # mapped degree level is the ordinary migrated case, not an error, and an
        # inner join would silently drop exactly those rows.
        .outerjoin(Institution, Institution.id == EducationEntry.institution_id)
        .outerjoin(Country, Country.id == Institution.country_id)
        .outerjoin(DegreeLevel, DegreeLevel.id == EducationEntry.degree_level_id)
        .where(*education_of(user_id))
        # **The entry the user ticked "most recent" leads** (owner, 15 Dec: the
        # tick exists to show that degree first); with none ticked, which is
        # nearly every migrated profile (D98), the newest by `date_end` leads.
        # `date_start` breaks the tie between two entries that ended in the same
        # year, and `id` makes the order total so a page cannot shuffle.
        .order_by(
            EducationEntry.is_most_recent.desc(),
            EducationEntry.date_end.desc().nulls_last(),
            EducationEntry.date_start.desc().nulls_last(),
            EducationEntry.id.desc(),
        )
    )


async def list_education(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
    """One user's degrees, most recent first."""
    return [dict(row) for row in (await session.execute(_education_statement(user_id))).mappings()]


async def get_goal(session: AsyncSession, user_id: UUID) -> dict[str, Any] | None:
    """The user's goal, or ``None``. There is at most one.

    ``mentee_goals.user_id`` is ``unique=True`` and the model states "1:1 with
    the user". This returned a list until a write test hit the constraint —
    a list that could only ever hold zero or one, telling every client that
    goals are a collection.

    Countries and needs are fetched per goal rather than as one join, because a
    goal with three countries and four needs would otherwise come back as twelve
    rows to be de-duplicated in Python — a fan-out that is wrong slightly more
    often than it is written.
    """
    goals = (
        await session.execute(
            select(
                MenteeGoal.id,
                MenteeGoal.degree_goal_raw,
                MenteeGoal.field_of_study,
                MenteeGoal.target_start_term,
                MenteeGoal.notes,
                DegreeLevel.id.label("degree_goal_ref_id"),
                DegreeLevel.slug.label("degree_goal_slug"),
                DegreeLevel.display_name.label("degree_goal_name"),
            )
            .outerjoin(DegreeLevel, DegreeLevel.id == MenteeGoal.degree_goal_id)
            .where(MenteeGoal.user_id == user_id)
            .order_by(MenteeGoal.created_at)
        )
    ).mappings()

    countries = (
        await session.execute(
            select(Country.code, Country.display_name, MenteeGoalCountry.priority)
            # `select_from` is not decoration here: the projection names
            # `Country`, so without it SQLAlchemy infers `Country` as the FROM
            # and then cannot join it to itself.
            .select_from(MenteeGoalCountry)
            .join(Country, Country.id == MenteeGoalCountry.country_id)
            .where(MenteeGoalCountry.user_id == user_id)
            .order_by(MenteeGoalCountry.priority)
        )
    ).mappings()

    needs = (
        await session.execute(
            select(ServiceOffering.id, ServiceOffering.slug, ServiceOffering.display_name)
            .select_from(MenteeGoalNeed)
            .join(ServiceOffering, ServiceOffering.id == MenteeGoalNeed.service_offering_id)
            .where(MenteeGoalNeed.user_id == user_id)
            .order_by(ServiceOffering.sort_order)
        )
    ).mappings()

    # Both satellites hang off `user_id`, not off a goal id — the legacy shape,
    # kept deliberately (settled decision on the satellite tables). So they are
    # the same lists for every goal this user has, and attaching them per goal
    # would claim a per-goal relationship the data does not carry.
    shared_countries = [dict(row) for row in countries]
    shared_needs = [dict(row) for row in needs]
    first = next(iter(goals), None)
    if first is None:
        return None
    # The goal's own schools, in the mentee's order. Scoped by the owner through
    # the goal, not by the goal id alone; the institution is followed whatever
    # its review state (decision 63).
    schools = (
        await session.execute(
            select(
                MenteeGoalSchool.id,
                MenteeGoalSchool.institution_id,
                Institution.name.label("institution_name"),
                MenteeGoalSchool.school_name_raw,
                MenteeGoalSchool.position,
            )
            .select_from(MenteeGoalSchool)
            .join(MenteeGoal, MenteeGoal.id == MenteeGoalSchool.goal_id)
            .outerjoin(Institution, Institution.id == MenteeGoalSchool.institution_id)
            .where(MenteeGoal.user_id == user_id)
            .order_by(MenteeGoalSchool.position)
        )
    ).mappings()
    return dict(first) | {
        "countries": shared_countries,
        "needs": shared_needs,
        "schools": [dict(row) for row in schools],
    }


def _live_awards(user_id: Any) -> list[Any]:
    """One user's awards that are not deleted — every award reader's predicate.

    `deleted_at IS NULL` is not optional here, and it was missed once.
    `ix_user_awards_user` is declared `WHERE deleted_at IS NULL`, so a query
    without the predicate cannot use it.
    """
    return [UserAward.user_id == user_id, UserAward.deleted_at.is_(None)]


#: The order a profile lists awards in, newest first. Shared with `top_award`,
#: so the card's award is always the one the profile leads with.
AWARD_ORDER = (UserAward.year.desc().nulls_last(), UserAward.title)


def top_award(user_id: Any) -> Any:
    """The title of the award `list_awards` would put first — a scalar subquery.

    `user_id` may be a column of an outer query, which is how the discovery card
    reads it per row after the page limit.
    """
    return (
        select(UserAward.title)
        .where(*_live_awards(user_id))
        .order_by(*AWARD_ORDER)
        .limit(1)
        .scalar_subquery()
    )


async def list_awards(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
    """One user's scholarships and awards, newest first."""
    statement = (
        select(
            UserAward.id,
            UserAward.institution,
            UserAward.title,
            UserAward.year,
            UserAward.funding,
            UserAward.verification_status,
            UserAward.evidence_url,
            ScholarshipProgram.display_name.label("programme_name"),
        )
        .outerjoin(ScholarshipProgram, ScholarshipProgram.id == UserAward.scholarship_program_id)
        .where(*_live_awards(user_id))
        .order_by(*AWARD_ORDER)
    )
    return [dict(row) for row in (await session.execute(statement)).mappings()]


#: Each approval decision, and the state it leaves the mentor in.
_DECIDES = {
    MentorStatusType.APPROVED: ApprovalStatus.APPROVED,
    MentorStatusType.DECLINED: ApprovalStatus.DECLINED,
}


def latest_decision(column: Any, decision: MentorStatusType) -> Any:
    """`column` of this mentor's newest `decision` event, **only while it still
    stands**: after a later approval the old decline note describes nothing
    (Mentor Onboarding B2), and after a decline the old approval date is no
    "listed since". Correlated on the outer `MentorProfile`."""
    return (
        select(column)
        .where(
            MentorStatusEvent.mentor_user_id == MentorProfile.user_id,
            MentorStatusEvent.status_type == decision,
            MentorProfile.approval_status == _DECIDES[decision],
        )
        .order_by(MentorStatusEvent.created_at.desc(), MentorStatusEvent.id.desc())
        .limit(1)
        .correlate(MentorProfile)
        .scalar_subquery()
    )


async def get_mentor_profile(session: AsyncSession, user_id: UUID) -> dict[str, Any] | None:
    """A user's mentor profile, or ``None`` if they are not a mentor.

    ``None`` rather than an empty object: most users have no mentor profile, and
    an empty object would say "they are a mentor with nothing filled in", which
    is a different and wrong claim.

    **``requires_booking_confirmation`` comes from ``mentor_profiles`` again**,
    reversing the half of D88 that put it on the primary offering. It is
    ``NOT NULL`` there, so it is a bool for every mentor including one who has
    claimed no offering — the mentor row is the terminus and cannot be missing.
    The per-offering override is nullable and **is not resolved here**: nothing
    can set one yet (#21), and a ``COALESCE`` written before anything writes the
    overriding column would be a mechanism with no producer.

    **``default_meeting_venue`` is gone from this response**, with
    ``primary_session_type_id``. It was read through that pointer, and venue has
    no mentor-level home to fall back to — so the field is **absent** rather than
    null. Null would say *this mentor has no venue*, which is a claim about the
    mentor; venue is a property of an offering, and the owner sees it per
    offering in ``/me/session-types``.

    **This query no longer touches ``session_types`` or its booking configs at
    all.** The only join left is the country lookup.
    """
    row = (
        (
            await session.execute(
                select(
                    MentorProfile.id,
                    MentorProfile.headline,
                    MentorProfile.years_of_experience,
                    MentorProfile.approval_status,
                    MentorProfile.listing_status,
                    MentorProfile.requires_booking_confirmation,
                    MentorProfile.booking_window_days,
                    MentorProfile.break_after_minutes,
                    MentorProfile.default_duration_minutes,
                    MentorProfile.default_min_notice_minutes,
                    MentorProfile.return_on,
                    paused_by_mentor().label("paused_by_mentor"),
                    own_pause(MentorProfile.pause_reason).label("pause_reason"),
                    own_pause(MentorProfile.pause_note).label("pause_note"),
                    MentorProfile.submitted_at,
                    MentorProfile.approved_seen_at,
                    effective_limit().label("session_type_limit"),
                    latest_decision(MentorStatusEvent.reason, MentorStatusType.DECLINED).label(
                        "review_note"
                    ),
                    latest_decision(MentorStatusEvent.created_at, MentorStatusType.DECLINED).label(
                        "reviewed_at"
                    ),
                    MentorProfile.primary_study_program,
                    Country.code.label("primary_study_country_code"),
                    Country.display_name.label("primary_study_country_name"),
                )
                .outerjoin(Country, Country.id == MentorProfile.primary_study_country_id)
                .where(*own_profile(user_id))
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None

    # Shared with the public profile rather than repeated there. See
    # `infra/db/offerings.py` for why the filter lives inside it.
    # One id, because the shared query is batched for discovery. Absent from
    # the mapping means "this mentor claimed none", which is an empty list here.
    grouped = await offerings_for(session, [user_id])
    return dict(row) | {
        "offerings": grouped.get(user_id, []),
        # The public profile's reader too (decision 276).
        "guide_countries": await guide_countries_of(session, user_id),
    }


async def has_live_mentor_profile(session: AsyncSession, user_id: UUID) -> bool:
    """Whether ``user_id`` has a live mentor profile (`own_profile`): the one
    "is this caller a mentor" check, read before a create a non-mentor may not
    make (a second application, a session type)."""
    found = await session.execute(
        select(literal(1)).select_from(MentorProfile).where(*own_profile(user_id))
    )
    return found.first() is not None


async def stored_booking_window_days(session: AsyncSession, user_id: UUID) -> int | None:
    """The mentor's own booking window, or `None` (unset, or no live mentor).

    The one column the PATCH's range check needs, so it does not read the
    whole profile with its lists.
    """
    stored: int | None = (
        await session.execute(
            select(MentorProfile.booking_window_days).where(*own_profile(user_id))
        )
    ).scalar_one_or_none()
    return stored


async def list_languages(session: AsyncSession, user_id: UUID) -> list[dict[str, Any]]:
    """The languages a user speaks, alphabetically.

    **Not "primary first", though the column invites it.** `user_languages` has
    `is_primary`, and the ETL writes `false` on every migrated row — it is
    derived from a Bubble column that carries no such distinction (D27). Ordering
    by a field that is uniformly one value is a rule that does nothing and reads
    as though it does, which is the same shape as `is_most_recent` on education
    and `verification_status` on awards. Alphabetical is honest and total.

    `proficiency` is deliberately absent from the projection. The column is
    `NOT NULL` with a `'fluent'` default and the ETL never sets it, so every
    migrated row claims fluency nobody was asked about. It becomes returnable
    when a write path collects it.
    """
    statement = (
        select(
            Language.id,
            Language.display_name,
            Language.code_639_3.label("code"),
        )
        .join(UserLanguage, UserLanguage.language_id == Language.id)
        .where(UserLanguage.user_id == user_id)
        .order_by(Language.display_name)
    )
    return [dict(row) for row in (await session.execute(statement)).mappings()]
