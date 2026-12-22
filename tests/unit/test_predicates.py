"""The live-user predicate, asserted across every store that has one.

This file replaces the per-store check that lived in
``test_provisioning_store.py``. The point of moving it is the point of the
predicate itself: a rule with one representation needs one test, or the second
store gets a second copy of the check and eventually a second copy of the rule.

The history is worth keeping in view. ``deleted_at IS NULL`` was hand-typed into
five statements and missed on the fifth — the ``UPDATE`` — so a user soft-deleted
mid-run would have been handed a live Supabase account. No gate saw it: a
predicate inside SQL is not a symbol that ruff or mypy can bind.
"""

import inspect
from pathlib import Path
from types import ModuleType
from uuid import uuid4

import pytest
from sqlalchemy import Delete, Select, Update
from sqlalchemy.dialects import postgresql

from app.domain.enums import ApprovalStatus, MentorStatusType
from app.infra.db import asset_store, avatar_focus_store, interest_store, provisioning_store

PREDICATE = "deleted_at IS NULL"

#: Repo root, for the cross-artefact check at the end of this file.
PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Every store, and the statements it declares as touching existing user rows.
STORES: list[tuple[ModuleType, str]] = [
    (provisioning_store, "provisioning_store"),
    (asset_store, "asset_store"),
    (avatar_focus_store, "avatar_focus_store"),
    (interest_store, "interest_store"),
]


def sql(statement: object) -> str:
    return str(statement.compile(dialect=postgresql.dialect()))  # type: ignore[attr-defined]


@pytest.mark.parametrize(("module", "name"), STORES, ids=[name for _, name in STORES])
def test_no_declared_statement_omits_the_live_predicate(module: ModuleType, name: str) -> None:
    declared = module.USER_STATEMENTS
    assert declared, f"{name} declares no user statements — the check would be vacuous"

    for statement in declared:
        assert PREDICATE in sql(statement), f"{name}: {sql(statement)}"


@pytest.mark.parametrize(("module", "name"), STORES, ids=[name for _, name in STORES])
def test_every_statement_that_reads_users_is_declared(module: ModuleType, name: str) -> None:
    """The completeness half, and the one that keeps this honest.

    Checking only the declared tuple would pass forever against a new statement
    nobody added to it — the list would be guarding itself. This walks the module
    instead.

    ``INSERT`` is exempt: it creates the row, so there is no existing row for a
    soft-delete predicate to be about. So is any statement that never names
    ``users`` — the asset store's updates target ``user_profiles`` by ``user_id``
    and never join the parent.
    """
    statements = {
        attribute: value
        for attribute, value in inspect.getmembers(module)
        if isinstance(value, Select | Update | Delete)
    }
    assert statements, f"{name}: the walk found nothing — it is not looking where it thinks"

    undeclared = {
        attribute
        for attribute, statement in statements.items()
        if " users" in sql(statement).lower() and statement not in module.USER_STATEMENTS
    }
    assert not undeclared, f"{name}: not declared in USER_STATEMENTS: {sorted(undeclared)}"


def test_both_stores_share_one_predicate_object() -> None:
    """Not two equal expressions — the same object.

    Equality would pass against two independently written predicates that happen
    to agree today, which is exactly the state this change exists to end.
    """
    from app.infra.db.predicates import LIVE

    assert provisioning_store.LIVE is LIVE
    assert asset_store.LIVE is LIVE


# --------------------------------------------------------------------------
# Which mentors get a status event — one rule, two writers
# --------------------------------------------------------------------------

#: Approval states that record no event at all. The migration backfill spells
#: this out twice as ``WHERE approval_status <> 'pending'``; the ETL skips the
#: same mentors. Two writers of one table, and nothing in the type system links
#: them — which is the whole reason this section exists.
NO_HISTORY = frozenset({ApprovalStatus.PENDING})


def test_every_other_approval_status_is_a_real_status_type() -> None:
    """**The crossing that broke the loader, generalised.**

    ``ApprovalStatus.value`` is handed to a ``mentor_status_type`` parameter as a
    string, through raw SQL. mypy cannot see that the two enums are different, so
    ``pending`` reached the database and took a single-transaction load down with
    it — for the *default* state, which most of the export is in.

    Asserted over the whole enum rather than the one value that bit us: a status
    added later crosses the same gap, and fails here rather than at a cutover.
    """
    labels = {member.value for member in MentorStatusType}
    assert labels, "no status labels; this test would assert nothing"

    unmapped = sorted(
        status.value
        for status in ApprovalStatus
        if status not in NO_HISTORY and status.value not in labels
    )

    assert not unmapped, (
        f"{unmapped} would be written into `mentor_status_type`, which holds "
        f"{sorted(labels)}. Either map it, or add it to NO_HISTORY."
    )


def test_the_migration_excludes_the_same_mentors_the_etl_does() -> None:
    """The two writers of ``mentor_status_events`` must agree on who has none.

    A per-event filter — seeding only values the enum happens to accept — looks
    equivalent and diverges here: a pending mentor's ``listing_status`` is
    ``unlisted``, which *is* a member, so that version seeds a listing event the
    backfill does not, and a mentor's history depends on whether they arrived by
    migration or by ETL.

    Matched on the migration that **writes** the table, not one that merely names
    it: an earlier revision mentions it in prose, and matching the mention picked
    that file and failed for the wrong reason.
    """
    backfills = [
        text
        for text in (
            path.read_text(encoding="utf-8")
            for path in (PROJECT_ROOT / "migrations" / "versions").glob("*.py")
        )
        if "INSERT INTO mentor_status_events" in text
    ]
    assert backfills, "no migration seeds this table; this test would assert nothing"

    backfill = "\n".join(backfills)
    for status in NO_HISTORY:
        assert f"approval_status <> '{status.value}'" in backfill, (
            f"the ETL skips {status.value} mentors and the backfill does not"
        )


def test_the_live_user_rule_is_written_only_in_predicates() -> None:
    """`LIVE` is the one spelling of "this account still exists".

    Three stores once typed `User.deleted_at.is_(None)` themselves beside the
    helper; each was right, and each would have stayed behind when "live" gains
    a condition (a suspended account, say). Everything else imports `LIVE`.
    """
    source = PROJECT_ROOT / "src" / "app"
    copies = [
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in source.rglob("*.py")
        if path.name != "predicates.py" and "User.deleted_at.is_(None)" in path.read_text("utf-8")
    ]
    assert copies == []


# --------------------------------------------------------------------------
# A live mentor profile, a live education entry: one spelling each
# --------------------------------------------------------------------------


def test_a_live_profile_is_one_clause() -> None:
    from app.infra.db.predicates import profile_live

    assert sql(profile_live()) == "mentor_profiles.deleted_at IS NULL"


def test_own_profile_scopes_to_the_user_and_the_live_profile() -> None:
    """Object-level scope in the query: the user's row, and only a live one."""
    from app.infra.db.predicates import own_profile

    user = uuid4()
    clauses = [sql(clause) for clause in own_profile(user)]

    assert clauses == [
        "mentor_profiles.user_id = %(user_id_1)s::UUID",
        "mentor_profiles.deleted_at IS NULL",
    ]


@pytest.mark.parametrize(
    "name", ["application_in_review", "application_approved", "application_declined"]
)
def test_each_application_state_is_on_a_live_profile(name: str) -> None:
    from app.infra.db import predicates

    clauses = [sql(clause) for clause in getattr(predicates, name)()]

    assert "mentor_profiles.deleted_at IS NULL" in clauses


def test_education_of_scopes_to_the_user_and_the_live_entry() -> None:
    from app.infra.db.predicates import education_live, education_of

    user = uuid4()

    assert sql(education_live()) == "education_entries.deleted_at IS NULL"
    assert [sql(clause) for clause in education_of(user)] == [
        "education_entries.user_id = %(user_id_1)s::UUID",
        "education_entries.deleted_at IS NULL",
    ]


@pytest.mark.parametrize(
    "spelling",
    [
        "MentorProfile.deleted_at.is_(None)",
        "SessionType.deleted_at.is_(None)",
        "EducationEntry.deleted_at.is_(None)",
        'deleted_at IS NULL"',
    ],
)
def test_the_live_profile_and_education_rules_are_written_only_in_predicates(
    spelling: str,
) -> None:
    """`profile_live` and `education_live` are the one spelling of each rule;
    every store composes them, so a third condition lands everywhere at once.
    The last spelling is the raw SQL form a route once held."""
    source = PROJECT_ROOT / "src" / "app"
    copies = [
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in source.rglob("*.py")
        if path.name != "predicates.py"
        and "models" not in path.parts
        and "etl" not in path.parts
        and path.name != "demo_seed.py"
        and spelling in path.read_text("utf-8")
        and (spelling != 'deleted_at IS NULL"' or "mentor_profiles" in path.read_text("utf-8"))
    ]
    assert copies == []


# --------------------------------------------------------------------------
# A mentor's all-time held and missed counts
# --------------------------------------------------------------------------


def test_the_all_time_held_count_correlates_to_the_profile() -> None:
    """The admin mentor list's and the card's figure: `held_count` all time,
    correlated to the outer `mentor_profiles`, the same SQL the two hand-built
    subqueries compiled to."""
    from sqlalchemy import func, select

    from app.infra.db.models.mentoring import MentorProfile
    from app.infra.db.models.sessions import Session
    from app.infra.db.session_stats import delivered, held, held_count

    before = (
        select(func.count())
        .select_from(Session)
        .where(held(MentorProfile.user_id, None))
        .correlate(MentorProfile)
        .scalar_subquery()
    )
    card = (
        select(func.count())
        .select_from(Session)
        .where(delivered(MentorProfile.user_id))
        .correlate(MentorProfile)
        .scalar_subquery()
    )
    now = held_count(MentorProfile.user_id, None, correlate=MentorProfile)

    assert sql(select(MentorProfile.id, now)) == sql(select(MentorProfile.id, before))
    assert sql(select(MentorProfile.id, now)) == sql(select(MentorProfile.id, card))
    assert sql(select(MentorProfile.id, now)).count("FROM mentor_profiles") == 1


def test_the_all_time_missed_count_correlates_to_the_profile() -> None:
    from sqlalchemy import func, select

    from app.infra.db.models.mentoring import MentorProfile
    from app.infra.db.models.sessions import Session
    from app.infra.db.session_stats import missed, missed_count

    before = (
        select(func.count())
        .select_from(Session)
        .where(missed(MentorProfile.user_id, None))
        .correlate(MentorProfile)
        .scalar_subquery()
    )
    now = missed_count(MentorProfile.user_id, None, correlate=MentorProfile)

    assert sql(select(MentorProfile.id, now)) == sql(select(MentorProfile.id, before))
    assert sql(select(MentorProfile.id, now)).count("FROM mentor_profiles") == 1
