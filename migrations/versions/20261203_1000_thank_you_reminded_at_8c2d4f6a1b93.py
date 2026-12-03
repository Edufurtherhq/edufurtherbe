"""When an admin last reminded a mentee to record their thank-you (decision 372).

``thank_you_video_invites.reminded_at`` (nullable, no default): stamped by
``POST /api/v1/admin/thank-you-videos/remind``, which refuses a second
reminder inside 24 hours. The automation's own reminders are not stored; they
are derived from the invite's ``created_at``.

Expand only: adding a nullable column without a default is a catalogue change,
and every existing row reads as never reminded by an admin, which is true.

Downgrade drops the column; the reminder times recorded since are lost, and a
second reminder inside 24 hours becomes possible again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "8c2d4f6a1b93"
down_revision: str | Sequence[str] | None = "5e3b9c1d7a24"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column(
        "thank_you_video_invites",
        sa.Column("reminded_at", sa.TIMESTAMP(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.drop_column("thank_you_video_invites", "reminded_at")
