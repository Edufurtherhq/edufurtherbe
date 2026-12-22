"""What the year-end wraps migration leaves behind (decision 379).

Split from `test_migrations.py` by area, as the file-size limit asks
(non-negotiable 11); the helpers are imported from there, not copied.
"""

import asyncpg
import pytest
from alembic import command
from tests.integration.helpers.migrations import ConfigFactory, MigrateTo, execute, scalar

pytestmark = pytest.mark.db

REVISION = "dd56c726da1a"

MENTOR = "00000000-0000-7000-8000-000000000001"
OTHER_MENTOR = "00000000-0000-7000-8000-000000000002"
EDITION = "00000000-0000-7000-8000-0000000000e1"
OTHER_EDITION = "00000000-0000-7000-8000-0000000000e2"

SEED_TEMPLATE = """
INSERT INTO users (id, auth_id, email, primary_role, timezone) VALUES
  ('{mentor}', gen_random_uuid(), 'mentor@example.test', 'mentor', 'UTC'),
  ('{other}', gen_random_uuid(), 'other@example.test', 'mentor', 'UTC');
"""
SEED = SEED_TEMPLATE.format(mentor=MENTOR, other=OTHER_MENTOR)

#: An edition's columns and their literals; a test overrides one by name.
EDITION_COLUMNS = {
    "key": "'mentor_2026'",
    "kind": "'mentor_letter'",
    "year": "2026",
    "window_start": "'2026-01-01T00:00:00Z'",
    "window_end": "'2027-01-01T00:00:00Z'",
    "audience_rule": "'held_session'",
    "design_version": "'v2'",
}
EDITIONS = "SELECT count(*) FROM wrap_editions"
MENTOR_TABLES = ("mentor_wrap_content", "mentor_wrap_state", "mentor_wrap_overrides")
#: What a row of each per-mentor table needs beside its edition and mentor.
MENTOR_ROW_EXTRA = {
    "mentor_wrap_content": (", content, content_version", ", '{}', 'v1'"),
    "mentor_wrap_state": ("", ""),
    "mentor_wrap_overrides": ("", ""),
}


def edition(**overrides: str) -> str:
    """One edition row; ``overrides`` replace a column's literal, and an
    ``id`` override names the row."""
    columns = {"id": f"'{EDITION}'", **EDITION_COLUMNS, **overrides}
    return (
        f"INSERT INTO wrap_editions ({', '.join(columns)}) "  # noqa: S608
        f"VALUES ({', '.join(columns.values())})"
    )


def mentor_row(
    table: str, mentor: str = MENTOR, edition_id: str = EDITION, extra: str = "", values: str = ""
) -> str:
    """One row of a per-mentor table; ``extra`` and ``values`` add columns."""
    base_extra, base_values = MENTOR_ROW_EXTRA[table]
    return (
        f"INSERT INTO {table} (edition_id, mentor_id{base_extra}{extra}) "  # noqa: S608
        f"VALUES ('{edition_id}', '{mentor}'{base_values}{values})"
    )


def count(table: str) -> str:
    return f"SELECT count(*) FROM {table}"  # noqa: S608


def upgraded(url: str, migrate_to: MigrateTo) -> None:
    migrate_to(url, REVISION)
    execute(url, SEED)


def with_edition(url: str, migrate_to: MigrateTo) -> None:
    upgraded(url, migrate_to)
    execute(url, edition())


def test_an_edition_starts_as_a_draft_with_empty_switches_and_words(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    with_edition(disposable_database, migrate_to)

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM wrap_editions WHERE status = 'draft' AND flags = '{}' "
            "AND content = '{}' AND live_at IS NULL AND content_version IS NULL "
            "AND created_at IS NOT NULL AND updated_at IS NOT NULL",
        )
        == 1
    )


def test_an_edition_key_is_unique(disposable_database: str, migrate_to: MigrateTo) -> None:
    with_edition(disposable_database, migrate_to)

    with pytest.raises(asyncpg.UniqueViolationError):
        execute(disposable_database, edition(id=f"'{OTHER_EDITION}'", year="2027"))
    assert scalar(disposable_database, EDITIONS) == 1


def test_one_edition_of_each_kind_a_year(disposable_database: str, migrate_to: MigrateTo) -> None:
    with_edition(disposable_database, migrate_to)

    with pytest.raises(asyncpg.UniqueViolationError):
        execute(disposable_database, edition(id=f"'{OTHER_EDITION}'", key="'mentor_2026_b'"))
    # The positive cases: the other kind the same year, and the same kind next year.
    execute(
        disposable_database,
        edition(
            id="gen_random_uuid()",
            key="'platform_2026'",
            kind="'platform'",
            audience_rule="'approved_mentor'",
        ),
    )
    execute(disposable_database, edition(id="gen_random_uuid()", key="'mentor_2027'", year="2027"))
    assert scalar(disposable_database, EDITIONS) == 3


@pytest.mark.parametrize(
    ("column", "literal"),
    [
        ("key", "'Mentor-2026'"),
        ("key", "''"),
        ("kind", "'letter'"),
        ("audience_rule", "'everyone'"),
        ("status", "'published'"),
        ("year", "1999"),
        ("year", "2101"),
        ("window_end", "'2026-01-01T00:00:00Z'"),
        ("design_version", "''"),
        ("content_version", "''"),
        ("flags", "'[]'"),
        ("content", "'\"words\"'"),
    ],
)
def test_the_database_refuses_an_impossible_edition(
    disposable_database: str, migrate_to: MigrateTo, column: str, literal: str
) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, edition(**{column: literal}))
    assert scalar(disposable_database, EDITIONS) == 0


@pytest.mark.parametrize("status", ["live", "archived"])
def test_a_live_or_archived_edition_says_when_it_went_live(
    disposable_database: str, migrate_to: MigrateTo, status: str
) -> None:
    upgraded(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, edition(status=f"'{status}'"))
    execute(disposable_database, edition(status=f"'{status}'", live_at="now()"))
    assert scalar(disposable_database, EDITIONS) == 1


@pytest.mark.parametrize("status", ["draft", "preview"])
def test_a_draft_or_preview_edition_needs_no_live_time(
    disposable_database: str, migrate_to: MigrateTo, status: str
) -> None:
    upgraded(disposable_database, migrate_to)

    execute(disposable_database, edition(status=f"'{status}'"))
    assert scalar(disposable_database, EDITIONS) == 1


@pytest.mark.parametrize("table", MENTOR_TABLES)
def test_one_row_per_mentor_per_edition(
    disposable_database: str, migrate_to: MigrateTo, table: str
) -> None:
    with_edition(disposable_database, migrate_to)
    execute(disposable_database, edition(id=f"'{OTHER_EDITION}'", key="'m27'", year="2027"))
    execute(disposable_database, mentor_row(table))

    with pytest.raises(asyncpg.UniqueViolationError):
        execute(disposable_database, mentor_row(table))
    # The positive cases: another mentor, and the same mentor in another edition.
    execute(disposable_database, mentor_row(table, mentor=OTHER_MENTOR))
    execute(disposable_database, mentor_row(table, edition_id=OTHER_EDITION))
    assert scalar(disposable_database, count(table)) == 3


@pytest.mark.parametrize("table", MENTOR_TABLES)
def test_deleting_the_mentor_or_the_edition_deletes_the_row(
    disposable_database: str, migrate_to: MigrateTo, table: str
) -> None:
    with_edition(disposable_database, migrate_to)
    execute(disposable_database, mentor_row(table))
    execute(disposable_database, mentor_row(table, mentor=OTHER_MENTOR))

    execute(disposable_database, f"DELETE FROM users WHERE id = '{MENTOR}'")  # noqa: S608
    assert scalar(disposable_database, count(table)) == 1

    execute(disposable_database, f"DELETE FROM wrap_editions WHERE id = '{EDITION}'")  # noqa: S608
    assert scalar(disposable_database, count(table)) == 0


def test_a_mentor_state_starts_empty(disposable_database: str, migrate_to: MigrateTo) -> None:
    with_edition(disposable_database, migrate_to)

    execute(disposable_database, mentor_row("mentor_wrap_state"))

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM mentor_wrap_state WHERE quiz_answers = '{}' AND goals IS NULL "
            "AND first_opened_at IS NULL AND sealed_at IS NULL AND banner_dismissed_at IS NULL",
        )
        == 1
    )


def test_goals_come_with_the_time_they_were_set(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    with_edition(disposable_database, migrate_to)
    goals = '{"mentees": 10, "hours": 20, "sessions": 15}'

    with pytest.raises(asyncpg.CheckViolationError):
        execute(
            disposable_database,
            mentor_row("mentor_wrap_state", extra=", goals", values=f", '{goals}'"),
        )
    with pytest.raises(asyncpg.CheckViolationError):
        execute(
            disposable_database,
            mentor_row("mentor_wrap_state", extra=", goals_set_at", values=", now()"),
        )
    execute(
        disposable_database,
        mentor_row(
            "mentor_wrap_state", extra=", goals, goals_set_at", values=f", '{goals}', now()"
        ),
    )
    assert scalar(disposable_database, count("mentor_wrap_state")) == 1


@pytest.mark.parametrize(
    ("table", "extra", "values"),
    [
        ("mentor_wrap_state", ", quiz_answers", ", '[]'"),
        ("mentor_wrap_state", ", goals, goals_set_at", ", '[1]', now()"),
        ("mentor_wrap_state", ", last_scene_key", ", ''"),
    ],
    ids=["quiz answers not an object", "goals not an object", "empty scene"],
)
def test_the_database_refuses_an_impossible_mentor_row(
    disposable_database: str, migrate_to: MigrateTo, table: str, extra: str, values: str
) -> None:
    with_edition(disposable_database, migrate_to)
    with pytest.raises(asyncpg.CheckViolationError):
        execute(disposable_database, mentor_row(table, extra=extra, values=values))
    assert scalar(disposable_database, count(table)) == 0


CONTENT_ROW = (
    "INSERT INTO mentor_wrap_content (edition_id, mentor_id, content, content_version) "
    "VALUES ('{edition}', '{mentor}', {content}, {version})"
)


@pytest.mark.parametrize(
    ("content", "version"),
    [("'\"words\"'", "'v1'"), ("'{}'", "''")],
    ids=["content not an object", "empty version"],
)
def test_the_database_refuses_impossible_letter_words(
    disposable_database: str, migrate_to: MigrateTo, content: str, version: str
) -> None:
    with_edition(disposable_database, migrate_to)

    with pytest.raises(asyncpg.CheckViolationError):
        execute(
            disposable_database,
            CONTENT_ROW.format(edition=EDITION, mentor=MENTOR, content=content, version=version),
        )
    # The positive case: words and their version.
    execute(
        disposable_database,
        CONTENT_ROW.format(edition=EDITION, mentor=MENTOR, content="'{}'", version="'v1'"),
    )
    assert scalar(disposable_database, count("mentor_wrap_content")) == 1


def test_an_override_defaults_to_nothing_hidden(
    disposable_database: str, migrate_to: MigrateTo
) -> None:
    with_edition(disposable_database, migrate_to)

    execute(disposable_database, mentor_row("mentor_wrap_overrides"))
    execute(
        disposable_database,
        mentor_row(
            "mentor_wrap_overrides",
            mentor=OTHER_MENTOR,
            extra=", excluded, hide_scenes, note",
            values=", true, ARRAY['rating'], 'asked'",
        ),
    )

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM mentor_wrap_overrides "  # noqa: S608
            f"WHERE mentor_id = '{MENTOR}' AND NOT excluded AND hide_scenes = '{{}}'",
        )
        == 1
    )


def test_downgrade_drops_every_table(
    disposable_database: str, migrate_to: MigrateTo, make_alembic_config: ConfigFactory
) -> None:
    with_edition(disposable_database, migrate_to)
    execute(disposable_database, mentor_row("mentor_wrap_state"))

    command.downgrade(make_alembic_config(disposable_database), "d3f8a6c2e517")

    assert (
        scalar(
            disposable_database,
            "SELECT count(*) FROM information_schema.tables WHERE table_name IN "
            "('wrap_editions', 'mentor_wrap_content', 'mentor_wrap_state', "
            "'mentor_wrap_overrides')",
        )
        == 0
    )
