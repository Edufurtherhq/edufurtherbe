"""What `e7b4c1d9a2f6` leaves behind, beyond "the chain runs" (decision 390).

Split from `test_migrations.py` by area, as the file-size limit asks
(non-negotiable 11); the helpers are imported from there, not copied.
"""

import pytest
from alembic import command
from tests.integration.helpers.migrations import ConfigFactory, MigrateTo, execute, scalar

from app.domain.enums import PauseReason
from app.domain.listing import PAUSE_NOTE_MAX_LENGTH

pytestmark = pytest.mark.db

REVISION = "e7b4c1d9a2f6"
PREVIOUS = "c3e9a17b52d4"

#: One unlisted mentor, built in SQL: the app's factories need head.
SEED = """
INSERT INTO users (id, auth_id, email, primary_role, timezone) VALUES
  ('00000000-0000-7000-8000-000000000001', gen_random_uuid(), 'm@example.test',
   'mentor', 'Africa/Lagos');
INSERT INTO mentor_profiles (user_id, headline, listing_status)
VALUES ('00000000-0000-7000-8000-000000000001', 'I help', 'unlisted');
"""

SET = (
    "UPDATE mentor_profiles SET listing_status = '{}', pause_reason = {}, pause_note = {} "
    "WHERE user_id = '00000000-0000-7000-8000-000000000001'"
)

LISTED = (
    "INSERT INTO mentor_status_events (mentor_user_id, status_type, created_by) "
    "VALUES ('00000000-0000-7000-8000-000000000001', 'listed', NULL)"
)

STORED = (
    "SELECT concat_ws('/', listing_status, pause_reason, pause_note) FROM mentor_profiles "
    "WHERE user_id = '00000000-0000-7000-8000-000000000001'"
)

COLUMNS = (
    "SELECT count(*) FROM information_schema.columns WHERE table_name = "
    "'mentor_profiles' AND column_name IN ('pause_reason', 'pause_note')"
)

DEFINITION = "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = '{}'"


def stored_as(status: str = "unlisted", reason: str = "NULL", note: str = "NULL") -> str:
    return SET.format(status, reason, note)


def test_the_columns_carry_their_invariants(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    """A known reason, only while unlisted; a bounded note, only beside a reason;
    both cleared by any listing. No reason at all stays allowed."""
    migrate_to(disposable_database, REVISION)
    execute(disposable_database, SEED)

    execute(disposable_database, stored_as())
    execute(
        disposable_database, stored_as(reason="'other'", note=f"'{'x' * PAUSE_NOTE_MAX_LENGTH}'")
    )
    assert scalar(disposable_database, STORED) == "unlisted/other/" + "x" * PAUSE_NOTE_MAX_LENGTH

    execute(disposable_database, LISTED)
    assert scalar(disposable_database, STORED) == "listed"

    with pytest.raises(Exception, match="ck_mentor_profiles_pause_reason_is_known"):
        execute(disposable_database, stored_as(reason="'bored'"))
    with pytest.raises(Exception, match="ck_mentor_profiles_pause_reason_while_unlisted"):
        execute(disposable_database, stored_as(status="listed", reason="'other'"))
    with pytest.raises(Exception, match="ck_mentor_profiles_pause_note_has_reason"):
        execute(disposable_database, stored_as(note="'a note alone'"))
    with pytest.raises(Exception, match="ck_mentor_profiles_pause_note_length"):
        execute(
            disposable_database,
            stored_as(reason="'other'", note=f"'{'x' * (PAUSE_NOTE_MAX_LENGTH + 1)}'"),
        )


def test_the_constraints_name_what_the_code_does(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    """The migration spells its values out; these pin them to the enum and the
    bound the API and the model read, so the two cannot drift."""
    migrate_to(disposable_database, REVISION)

    reason = str(
        scalar(disposable_database, DEFINITION.format("ck_mentor_profiles_pause_reason_is_known"))
    )
    note = str(
        scalar(disposable_database, DEFINITION.format("ck_mentor_profiles_pause_note_length"))
    )

    assert all(f"'{member.value}'" in reason for member in PauseReason)
    assert reason.count("'") == 2 * len(PauseReason)
    assert note == f"CHECK ((char_length(pause_note) <= {PAUSE_NOTE_MAX_LENGTH}))"


def test_the_downgrade_removes_the_columns_and_keeps_the_projection(
    disposable_database: str, make_alembic_config: ConfigFactory, migrate_to: MigrateTo
) -> None:
    config = make_alembic_config(disposable_database)
    migrate_to(disposable_database, REVISION)

    command.downgrade(config, PREVIOUS)

    assert scalar(disposable_database, COLUMNS) == 0
    # The restored projection still lists, without the columns it no longer has.
    execute(disposable_database, SEED)
    execute(disposable_database, LISTED)
    assert scalar(disposable_database, "SELECT listing_status FROM mentor_profiles") == "listed"
    command.upgrade(config, REVISION)
    assert scalar(disposable_database, COLUMNS) == 2
