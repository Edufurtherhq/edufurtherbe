"""What `c7e2a9d41f58` leaves behind (decision 393). Helpers and the seed are
imported, not copied."""

import runpy

import pytest
from alembic import command
from tests.integration.helpers.migrations import ConfigFactory, MigrateTo, execute, scalar
from tests.integration.helpers.migrations_meet_fallback import SEED

from app.domain.attendance import COUNTED_CALL_PROBLEMS
from conftest import PROJECT_ROOT

pytestmark = pytest.mark.db

REVISION = "c7e2a9d41f58"
PREVIOUS = "a4d7e2c91b36"

#: A template over literals only, so no caller value reaches SQL.
REPORTED = (
    "UPDATE session_participants SET call_trouble_type = {}, call_trouble_at = {} "
    "WHERE user_id = '00000000-0000-7000-8000-000000000002'"
)

COLUMNS = (
    "SELECT count(*) FROM information_schema.columns WHERE table_name = "
    "'session_participants' AND column_name IN ('call_trouble_type', 'call_trouble_at')"
)


def test_existing_rows_start_with_no_report(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    migrate_to(disposable_database, PREVIOUS)
    execute(disposable_database, SEED)
    command.upgrade(make_alembic_config(disposable_database), REVISION)

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM session_participants "
            "WHERE call_trouble_type IS NULL AND call_trouble_at IS NULL",
        )
        == 2
    )


def test_only_a_counted_problem_is_kept_and_always_with_its_time(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    """The migration's literal list is exactly the domain's set, and the
    database refuses anything else."""
    versions = PROJECT_ROOT / "migrations" / "versions"
    migration = runpy.run_path(str(next(versions.glob(f"*_{REVISION}.py"))))
    assert set(migration["COUNTED"]) == {str(p) for p in COUNTED_CALL_PROBLEMS}
    migrate_to(disposable_database, REVISION)
    execute(disposable_database, SEED)

    for problem in sorted(COUNTED_CALL_PROBLEMS):
        execute(disposable_database, REPORTED.format(f"'{problem}'", "now()"))

    with pytest.raises(Exception, match="ck_session_participants_call_trouble_type_counted"):
        execute(disposable_database, REPORTED.format("'cam_blocked_os'", "now()"))
    with pytest.raises(Exception, match="ck_session_participants_call_trouble_at_with_type"):
        execute(disposable_database, REPORTED.format("'join_error'", "NULL"))
    with pytest.raises(Exception, match="ck_session_participants_call_trouble_at_with_type"):
        execute(disposable_database, REPORTED.format("NULL", "now()"))


def test_the_downgrade_removes_the_columns(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    config = make_alembic_config(disposable_database)
    migrate_to(disposable_database, REVISION)

    command.downgrade(config, PREVIOUS)
    assert scalar(disposable_database, COLUMNS) == 0

    command.upgrade(config, REVISION)
    assert scalar(disposable_database, COLUMNS) == 2
