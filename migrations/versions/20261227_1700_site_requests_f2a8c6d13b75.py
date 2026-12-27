"""Requests sent from the public site's forms (PRD 36, B4).

- ``site_requests``: ``kind`` (which form), ``payload`` (its answers, checked by
  the endpoint before they are stored), ``contact_email`` (who to answer, and
  what a request to be forgotten is found by) and ``created_at``, which the
  clean-up job deletes by. Insert only, so no ``updated_at`` and no trigger.

The kinds are ``domain.enums.SiteRequestKind`` at the time of writing, copied as
literals because a migration must not change when the domain does.

Expand only: nothing reads or writes the table until the code that does ships.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f2a8c6d13b75"
down_revision: str | Sequence[str] | None = "c7e2a9d41f58"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.create_table(
        "site_requests",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("contact_email", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_site_requests")),
        sa.CheckConstraint(
            "kind IN ('partner', 'nomination', 'paid_interest')",
            name=op.f("ck_site_requests_kind_is_known"),
        ),
        sa.CheckConstraint(
            "contact_email = lower(contact_email)",
            name=op.f("ck_site_requests_contact_email_is_lowercase"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(payload) = 'object'", name=op.f("ck_site_requests_payload_is_object")
        ),
    )


def downgrade() -> None:
    """Drop the table, and every request in it."""
    op.execute("SET lock_timeout = '3s'")
    op.drop_table("site_requests")
