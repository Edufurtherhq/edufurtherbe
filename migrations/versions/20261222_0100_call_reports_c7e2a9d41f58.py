"""What the embedded call page reports, as entry trouble (decision 393).

- ``session_participants.call_trouble_type``: the last problem the call page
  reported for this party that counts as entry trouble, one of the counted
  call problems; cleared by a later join.
- ``session_participants.call_trouble_at``: when it was reported, set exactly
  when the type is.

Expand only: two nullable columns, null on every row, and two ``CHECK`` constraints that
hold for nulls, so each is added and validated at once, as ``a4d7e2c91b36``
does. The type list is written out here because a migration is a snapshot; the
model builds the same list from ``domain.attendance.COUNTED_CALL_PROBLEMS``, and
the migration test asserts the two are equal.

**Downgrade** drops both columns; entry trouble is then the presses alone, as
in 392.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c7e2a9d41f58"
down_revision: str | Sequence[str] | None = "a4d7e2c91b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PARTICIPANTS = "session_participants"

COUNTED = ("browser_unsupported", "cam_blocked_site", "join_error", "load_failed")

CHECKS = {
    "ck_session_participants_call_trouble_at_with_type": (
        "(call_trouble_at IS NULL) = (call_trouble_type IS NULL)"
    ),
    "ck_session_participants_call_trouble_type_counted": (
        "call_trouble_type IS NULL OR call_trouble_type IN ("
        + ", ".join(f"'{value}'" for value in COUNTED)
        + ")"
    ),
}


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column(PARTICIPANTS, sa.Column("call_trouble_type", sa.Text(), nullable=True))
    op.add_column(
        PARTICIPANTS, sa.Column("call_trouble_at", sa.TIMESTAMP(timezone=True), nullable=True)
    )
    for name, body in CHECKS.items():
        # `op.f`: the name is already rendered, so the convention must not prefix it again.
        op.create_check_constraint(op.f(name), PARTICIPANTS, body)


def downgrade() -> None:
    """Drop both columns and their checks with them."""
    op.execute("SET lock_timeout = '3s'")
    op.drop_column(PARTICIPANTS, "call_trouble_at")
    op.drop_column(PARTICIPANTS, "call_trouble_type")
