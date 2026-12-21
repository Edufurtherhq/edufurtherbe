"""What `a4d7e2c91b36` leaves behind, beyond "the chain runs" (decision 392).

Split from `test_migrations.py` by area, as the file-size limit asks
(non-negotiable 11); the helpers are imported from there, not copied.
"""

import pytest
from alembic import command
from tests.integration.test_migrations import ConfigFactory, MigrateTo, execute, scalar

pytestmark = pytest.mark.db

REVISION = "a4d7e2c91b36"
PREVIOUS = "e7b4c1d9a2f6"

MENTEE = "00000000-0000-7000-8000-000000000002"

#: One confirmed Daily session with both rows, built in SQL: the factories need head.
SEED = """
INSERT INTO users (id, auth_id, email, primary_role, timezone) VALUES
  ('00000000-0000-7000-8000-000000000001', gen_random_uuid(), 'mentor@example.test',
   'mentor', 'Africa/Lagos'),
  ('00000000-0000-7000-8000-000000000002', gen_random_uuid(), 'mentee@example.test',
   'mentee', 'Africa/Lagos');
INSERT INTO sessions (id, mentor_id, mentee_id, status, starts_at, duration_minutes,
                      meeting_provider, external_room_id)
VALUES ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000001',
        '00000000-0000-7000-8000-000000000002', 'confirmed', now(), 30, 'daily', 'ef-daily-x');
INSERT INTO session_participants (session_id, user_id, role) VALUES
  ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000001', 'mentor'),
  ('00000000-0000-7000-8000-0000000000a1', '00000000-0000-7000-8000-000000000002', 'mentee');
"""

#: Templates over literals only (the ids above), so no caller value reaches SQL.
PARTICIPANT = (
    "UPDATE session_participants SET entry_attempts = {}, entry_pending_since = {} "
    "WHERE user_id = '00000000-0000-7000-8000-000000000002'"
)
MOVED = (
    "UPDATE sessions SET moved_to_meet_at = {}, moved_to_meet_by = {} "
    "WHERE id = '00000000-0000-7000-8000-0000000000a1'"
)

COLUMNS = (
    "SELECT count(*) FROM information_schema.columns WHERE "
    "(table_name = 'session_participants' AND column_name IN "
    "('entry_attempts', 'entry_pending_since')) OR "
    "(table_name = 'sessions' AND column_name IN ('moved_to_meet_at', 'moved_to_meet_by'))"
)


def test_existing_rows_start_with_no_unanswered_press(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    """Every participant row reads zero presses and no pending press, and no
    session reads moved: nothing is stuck or moved until a press says so."""
    migrate_to(disposable_database, PREVIOUS)
    execute(disposable_database, SEED)
    command.upgrade(make_alembic_config(disposable_database), REVISION)

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM session_participants "
            "WHERE entry_attempts = 0 AND entry_pending_since IS NULL",
        )
        == 2
    )
    assert (
        scalar(disposable_database, "SELECT count(*) FROM sessions WHERE moved_to_meet_at IS NULL")
        == 1
    )


def test_the_columns_carry_their_invariants(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    """Presses and their first instant come together; a mover only with a move."""
    migrate_to(disposable_database, REVISION)
    execute(disposable_database, SEED)

    execute(disposable_database, PARTICIPANT.format(2, "now()"))
    execute(disposable_database, MOVED.format("now()", f"'{MENTEE}'"))
    execute(disposable_database, MOVED.format("now()", "NULL"))

    with pytest.raises(Exception, match="ck_session_participants_entry_attempts_not_negative"):
        execute(disposable_database, PARTICIPANT.format(-1, "NULL"))
    with pytest.raises(Exception, match="ck_session_participants_entry_pending_with_attempts"):
        execute(disposable_database, PARTICIPANT.format(1, "NULL"))
    with pytest.raises(Exception, match="ck_session_participants_entry_pending_with_attempts"):
        execute(disposable_database, PARTICIPANT.format(0, "now()"))
    with pytest.raises(Exception, match="ck_sessions_moved_to_meet_by_with_at"):
        execute(disposable_database, MOVED.format("NULL", f"'{MENTEE}'"))


def test_the_downgrade_removes_the_columns(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    config = make_alembic_config(disposable_database)
    migrate_to(disposable_database, REVISION)

    command.downgrade(config, PREVIOUS)
    assert scalar(disposable_database, COLUMNS) == 0

    command.upgrade(config, REVISION)
    assert scalar(disposable_database, COLUMNS) == 4
