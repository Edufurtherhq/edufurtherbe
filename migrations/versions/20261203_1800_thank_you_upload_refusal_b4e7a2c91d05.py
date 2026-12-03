"""Why a mentee's last thank-you upload was refused (decision 372).

``thank_you_video_invites.upload_refusal`` (nullable, no default): ``too_long``
when the clip ran past the limit and its slack, ``failed`` when the video host
could not process it. Either clip is deleted at the host; the invite stays
``invited`` and its page reads this to say why, until a new upload starts or a
clip is recorded. The values are ``domain.enums.UploadRefusal`` at the time of
writing, copied as a literal because a migration must not change when the
domain does.

Expand only: adding a nullable column without a default is a catalogue change,
and the ``CHECK`` passes every existing row because they are all null, which
reads as nothing refused: true, since no refusal was recorded before.

Downgrade drops the column and its constraint; a page then shows no reason for
an upload refused before, and the mentee can still upload again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b4e7a2c91d05"
down_revision: str | Sequence[str] | None = "8c2d4f6a1b93"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column("thank_you_video_invites", sa.Column("upload_refusal", sa.Text(), nullable=True))
    op.create_check_constraint(
        op.f("ck_thank_you_video_invites_upload_refusal_is_known"),
        "thank_you_video_invites",
        "upload_refusal IN ('too_long', 'failed')",
    )


def downgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.drop_constraint(
        op.f("ck_thank_you_video_invites_upload_refusal_is_known"),
        "thank_you_video_invites",
        type_="check",
    )
    op.drop_column("thank_you_video_invites", "upload_refusal")
