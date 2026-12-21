"""Meet fallback for a Daily join that will not open (decision 392).

- ``session_participants.entry_attempts``: presses of Join or Rejoin since
  Daily last saw this party, ``int NOT NULL DEFAULT 0``, never negative.
- ``session_participants.entry_pending_since``: the first of those presses,
  set exactly when ``entry_attempts`` is above zero.
- ``sessions.moved_to_meet_at`` / ``moved_to_meet_by``: when a stuck Daily
  session was moved to Google Meet, and by which party; the mover only beside
  the instant.

Expand only. A constant default on a new column is a catalogue change in
PostgreSQL 11 and later, so no table is rewritten; the nullable columns read
null on every row. Every ``CHECK`` holds for the defaults, so each is added and
validated at once, as ``e7b4c1d9a2f6`` does.

**Downgrade** drops the four columns; a stuck join then has no fallback, as
before 392.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a4d7e2c91b36"
down_revision: str | Sequence[str] | None = "e7b4c1d9a2f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PARTICIPANTS = "session_participants"
SESSIONS = "sessions"

PARTICIPANT_CHECKS = {
    "ck_session_participants_entry_attempts_not_negative": "entry_attempts >= 0",
    "ck_session_participants_entry_pending_with_attempts": (
        "(entry_pending_since IS NULL) = (entry_attempts = 0)"
    ),
}

SESSION_CHECKS = {
    "ck_sessions_moved_to_meet_by_with_at": (
        "moved_to_meet_by IS NULL OR moved_to_meet_at IS NOT NULL"
    ),
}


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column(
        PARTICIPANTS,
        sa.Column("entry_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        PARTICIPANTS,
        sa.Column("entry_pending_since", sa.TIMESTAMP(timezone=True), nullable=True),
    )
    op.add_column(SESSIONS, sa.Column("moved_to_meet_at", sa.TIMESTAMP(timezone=True)))
    op.add_column(SESSIONS, sa.Column("moved_to_meet_by", sa.Uuid()))
    op.create_foreign_key(
        op.f("fk_sessions_moved_to_meet_by_users"),
        SESSIONS,
        "users",
        ["moved_to_meet_by"],
        ["id"],
        ondelete="RESTRICT",
    )
    for name, body in PARTICIPANT_CHECKS.items():
        # `op.f`: the name is already rendered, so the convention must not prefix it again.
        op.create_check_constraint(op.f(name), PARTICIPANTS, body)
    for name, body in SESSION_CHECKS.items():
        op.create_check_constraint(op.f(name), SESSIONS, body)


def downgrade() -> None:
    """Drop the four columns, their checks and the mover's key with them."""
    op.execute("SET lock_timeout = '3s'")
    op.drop_column(SESSIONS, "moved_to_meet_by")
    op.drop_column(SESSIONS, "moved_to_meet_at")
    op.drop_column(PARTICIPANTS, "entry_pending_since")
    op.drop_column(PARTICIPANTS, "entry_attempts")
