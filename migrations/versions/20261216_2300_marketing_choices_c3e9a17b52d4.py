"""Marketing choices: each address's latest Emailit marketing choice (decision 382).

- ``marketing_choices``: ``address_hash`` (SHA-256 of the normalised address,
  never the address), ``choice`` (``unsubscribed`` or ``resubscribed``) and
  ``chosen_at`` (Emailit's time for it). ``UNIQUE (address_hash)``: one row per
  address, and the conflict target the webhook's conditional upsert orders
  choices on. Rule 10 keeps a ``uuid`` id. Has ``updated_at``, so it gets the
  trigger. Every constraint name is written out.

The choice values are ``domain.enums.MarketingChoice`` at the time of writing,
copied as literals because a migration must not change when the domain does.

Expand only: nothing reads or writes the table until the code that does ships.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c3e9a17b52d4"
down_revision: str | Sequence[str] | None = "dd56c726da1a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.create_table(
        "marketing_choices",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("address_hash", postgresql.BYTEA(), nullable=False),
        sa.Column("choice", sa.Text(), nullable=False),
        sa.Column("chosen_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_marketing_choices")),
        sa.UniqueConstraint("address_hash", name=op.f("uq_marketing_choices_address_hash")),
        sa.CheckConstraint(
            "choice IN ('unsubscribed', 'resubscribed')",
            name=op.f("ck_marketing_choices_choice_is_known"),
        ),
        sa.CheckConstraint(
            "octet_length(address_hash) = 32",
            name=op.f("ck_marketing_choices_address_hash_length"),
        ),
    )
    # Has ``updated_at``, so it gets the trigger that keeps it moving.
    op.execute(
        "CREATE TRIGGER trg_set_updated_at BEFORE UPDATE ON marketing_choices "
        "FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
    )


def downgrade() -> None:
    """Drop the table; choices are then ordered by nothing, as before 382."""
    op.execute("SET lock_timeout = '3s'")
    op.drop_table("marketing_choices")
