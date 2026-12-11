"""Year-end wraps: editions, and each mentor's letter words, state and overrides (decision 379).

- ``wrap_editions``: one year's wrap of one kind. ``key`` is unique and
  slug-shaped (``^[a-z0-9_]+$``); ``UNIQUE (kind, year)``, so a year has one
  edition of each kind. The window is half-open UTC and never empty. ``kind``,
  ``status`` and ``audience_rule`` are text with a check (settled decision
  #100); the value lists are ``domain.enums`` ``WrapKind``, ``WrapStatus`` and
  ``WrapAudience`` at the time of writing, copied as literals because a
  migration must not change when the domain does. ``flags`` and ``content`` are
  JSON objects; a live or archived edition has ``live_at``.
- ``mentor_wrap_content``, ``mentor_wrap_state``, ``mentor_wrap_overrides``: one
  row per mentor per edition, ``UNIQUE (mentor_id, edition_id)`` with the mentor
  first so the purge's and the cascade's deletes by mentor use it. Deleting the
  mentor or the edition deletes the row. State's goals always carry the time
  they were set.
- No figure is stored anywhere (settled decision #56). Rule 10 keeps a ``uuid``
  id. Every constraint name is written out. Every table has ``updated_at``, so
  each gets the trigger.

Expand only: nothing reads or writes the tables until the code that does ships.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "dd56c726da1a"
down_revision: str | Sequence[str] | None = "d3f8a6c2e517"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("mentor_letter", "platform")
STATUSES = ("draft", "preview", "live", "archived")
AUDIENCES = ("held_session", "approved_mentor")
MENTOR_TABLES = ("mentor_wrap_content", "mentor_wrap_state", "mentor_wrap_overrides")
TABLES = ("wrap_editions", *MENTOR_TABLES)


def _known(column: str, values: tuple[str, ...]) -> str:
    """``check_is_known``'s rendering."""
    listed = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({listed})"


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column(
            name, sa.TIMESTAMP(timezone=True), server_default=sa.text("now()"), nullable=False
        )
        for name in ("created_at", "updated_at")
    ]


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.create_table(
        "wrap_editions",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("year", sa.Integer(), nullable=False),
        sa.Column("window_start", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("window_end", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("audience_rule", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("design_version", sa.Text(), nullable=False),
        sa.Column("flags", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("content", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False),
        sa.Column("content_version", sa.Text(), nullable=True),
        sa.Column("live_at", sa.TIMESTAMP(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_wrap_editions")),
        sa.UniqueConstraint("key", name=op.f("uq_wrap_editions_key")),
        sa.UniqueConstraint("kind", "year", name="uq_wrap_editions_kind_year"),
        sa.CheckConstraint("key ~ '^[a-z0-9_]+$'", name=op.f("ck_wrap_editions_key_format")),
        sa.CheckConstraint(_known("kind", KINDS), name=op.f("ck_wrap_editions_kind_is_known")),
        sa.CheckConstraint(
            _known("status", STATUSES), name=op.f("ck_wrap_editions_status_is_known")
        ),
        sa.CheckConstraint(
            _known("audience_rule", AUDIENCES),
            name=op.f("ck_wrap_editions_audience_rule_is_known"),
        ),
        sa.CheckConstraint(
            "year BETWEEN 2020 AND 2100", name=op.f("ck_wrap_editions_year_in_range")
        ),
        sa.CheckConstraint(
            "window_end > window_start", name=op.f("ck_wrap_editions_window_not_empty")
        ),
        sa.CheckConstraint(
            "design_version <> ''", name=op.f("ck_wrap_editions_design_version_not_empty")
        ),
        sa.CheckConstraint(
            "content_version <> ''", name=op.f("ck_wrap_editions_content_version_not_empty")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(flags) = 'object'", name=op.f("ck_wrap_editions_flags_is_object")
        ),
        sa.CheckConstraint(
            "jsonb_typeof(content) = 'object'", name=op.f("ck_wrap_editions_content_is_object")
        ),
        sa.CheckConstraint(
            "status NOT IN ('live', 'archived') OR live_at IS NOT NULL",
            name=op.f("ck_wrap_editions_live_has_time"),
        ),
    )
    op.create_table(
        "mentor_wrap_content",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("edition_id", sa.Uuid(), nullable=False),
        sa.Column("mentor_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mentor_wrap_content")),
        sa.ForeignKeyConstraint(
            ["edition_id"],
            ["wrap_editions.id"],
            name=op.f("fk_mentor_wrap_content_edition_id_wrap_editions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mentor_id"],
            ["users.id"],
            name=op.f("fk_mentor_wrap_content_mentor_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_content_mentor_id_edition_id"
        ),
        sa.Column("content", postgresql.JSONB(), nullable=False),
        sa.Column("content_version", sa.Text(), nullable=False),
        *_timestamps(),
        sa.CheckConstraint(
            "jsonb_typeof(content) = 'object'",
            name=op.f("ck_mentor_wrap_content_content_is_object"),
        ),
        sa.CheckConstraint(
            "content_version <> ''",
            name=op.f("ck_mentor_wrap_content_content_version_not_empty"),
        ),
    )
    op.create_table(
        "mentor_wrap_state",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("edition_id", sa.Uuid(), nullable=False),
        sa.Column("mentor_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mentor_wrap_state")),
        sa.ForeignKeyConstraint(
            ["edition_id"],
            ["wrap_editions.id"],
            name=op.f("fk_mentor_wrap_state_edition_id_wrap_editions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mentor_id"],
            ["users.id"],
            name=op.f("fk_mentor_wrap_state_mentor_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_state_mentor_id_edition_id"
        ),
        sa.Column("first_opened_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("last_scene_key", sa.Text(), nullable=True),
        sa.Column(
            "quiz_answers", postgresql.JSONB(), server_default=sa.text("'{}'"), nullable=False
        ),
        sa.Column("goals", postgresql.JSONB(), nullable=True),
        sa.Column("goals_set_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("sealed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("banner_dismissed_at", sa.TIMESTAMP(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(
            "jsonb_typeof(quiz_answers) = 'object'",
            name=op.f("ck_mentor_wrap_state_quiz_answers_is_object"),
        ),
        sa.CheckConstraint(
            "goals IS NULL OR jsonb_typeof(goals) = 'object'",
            name=op.f("ck_mentor_wrap_state_goals_is_object"),
        ),
        sa.CheckConstraint(
            "(goals IS NULL) = (goals_set_at IS NULL)",
            name=op.f("ck_mentor_wrap_state_goals_with_time"),
        ),
        sa.CheckConstraint(
            "last_scene_key <> ''", name=op.f("ck_mentor_wrap_state_last_scene_key_not_empty")
        ),
    )
    op.create_table(
        "mentor_wrap_overrides",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("edition_id", sa.Uuid(), nullable=False),
        sa.Column("mentor_id", sa.Uuid(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_mentor_wrap_overrides")),
        sa.ForeignKeyConstraint(
            ["edition_id"],
            ["wrap_editions.id"],
            name=op.f("fk_mentor_wrap_overrides_edition_id_wrap_editions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mentor_id"],
            ["users.id"],
            name=op.f("fk_mentor_wrap_overrides_mentor_id_users"),
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_overrides_mentor_id_edition_id"
        ),
        sa.Column("excluded", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "hide_scenes",
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        *_timestamps(),
    )
    # Each has ``updated_at``, so each gets the trigger that keeps it moving.
    for table in TABLES:
        op.execute(
            f"CREATE TRIGGER trg_set_updated_at BEFORE UPDATE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
        )


def downgrade() -> None:
    """Drop the tables, mentors' first; nothing reads them yet."""
    op.execute("SET lock_timeout = '3s'")
    for table in reversed(TABLES):
        op.drop_table(table)
