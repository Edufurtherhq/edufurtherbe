"""A reviewer's optional reason for a thank-you clip's verdict (decision 372).

``thank_you_video_invites.review_reason`` (nullable, no default): what the
marketing reviewer wrote with an approval or a rejection, 1 to 1000
characters (``domain.thank_you_videos.REVIEW_REASON_MAX_LENGTH`` at the time
of writing, copied as a literal because a migration must not change when the
domain does). Each review replaces it, so it always explains the current
verdict. It may name people, so it is never logged; the account purge deletes
it with the row.

Expand only: adding a nullable column without a default is a catalogue change,
and the ``CHECK`` passes every existing row because they are all null.

Downgrade drops the column and its constraint; the reasons recorded since are
lost, and the verdicts themselves are kept.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5e3b9c1d7a24"
down_revision: str | Sequence[str] | None = "771592e20d5a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column("thank_you_video_invites", sa.Column("review_reason", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_thank_you_video_invites_review_reason_length"),
        "thank_you_video_invites",
        "review_reason IS NULL OR char_length(review_reason) BETWEEN 1 AND 1000",
    )


def downgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.drop_constraint(
        op.f("ck_thank_you_video_invites_review_reason_length"),
        "thank_you_video_invites",
        type_="check",
    )
    op.drop_column("thank_you_video_invites", "review_reason")
