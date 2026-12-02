"""Thank-you video invites: one per mentee per campaign (decision 372).

- ``thank_you_video_invites``: the mentee's one-time link (only its SHA-256
  digest, 32 bytes), its expiry, the mentee's consent and its wording version,
  the clip on the video host (``video_provider`` plus provider-neutral ids and
  length), and marketing's review. Status and provider are text with a check
  (settled decision #100); the value lists are ``domain.enums``
  ``ThankYouInviteStatus`` and ``VideoProvider`` at the time of writing,
  copied as literals because a migration must not change when the domain does.
- ``UNIQUE (mentee_id, campaign)``: a mentee is asked once per campaign, and
  the purge's and the cascade's deletes by mentee use it as their index.
  ``UNIQUE (token_hash)``: one row per link. A mentee is never their own mentor;
  clip ids always name their host; consent always carries its wording; a clip
  past the invite always has consent and a host; a review always has its time.
  No index on ``reviewed_by``: users are anonymised, not deleted, in production,
  so its ``SET NULL`` fires only in tests and resets.
- Deleting either person deletes the invite; deleting the reviewer keeps the
  review and clears ``reviewed_by``. Rule 10 keeps a ``uuid`` id. Every
  constraint name is written out. Has ``updated_at``, so it gets the trigger.

Expand only: nothing reads or writes the table until the code that does ships.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "771592e20d5a"
down_revision: str | Sequence[str] | None = "db6fbb2aae43"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = ("invited", "uploaded", "approved", "rejected", "withdrawn")
PROVIDERS = ("mux",)


def _known(column: str, values: tuple[str, ...]) -> str:
    """``check_is_known``'s rendering; a NULL passes a CHECK, so a nullable
    column stays optional without saying so."""
    listed = ", ".join(f"'{v}'" for v in values)
    return f"{column} IN ({listed})"


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.create_table(
        "thank_you_video_invites",
        sa.Column("id", sa.Uuid(), server_default=sa.text("uuid_generate_v7()"), nullable=False),
        sa.Column("campaign", sa.Text(), nullable=False),
        sa.Column("mentee_id", sa.Uuid(), nullable=False),
        sa.Column("mentor_id", sa.Uuid(), nullable=False),
        sa.Column("token_hash", postgresql.BYTEA(), nullable=False),
        sa.Column("expires_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("status", sa.Text(), server_default=sa.text("'invited'"), nullable=False),
        sa.Column("consent_at", sa.TIMESTAMP(timezone=True), nullable=True),
        sa.Column("consent_version", sa.Text(), nullable=True),
        sa.Column("video_provider", sa.Text(), nullable=True),
        sa.Column("video_upload_id", sa.Text(), nullable=True),
        sa.Column("video_asset_id", sa.Text(), nullable=True),
        sa.Column("video_playback_id", sa.Text(), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.TIMESTAMP(timezone=True), nullable=True),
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_thank_you_video_invites")),
        sa.ForeignKeyConstraint(
            ["mentee_id"],
            ["users.id"],
            name=op.f("fk_thank_you_video_invites_mentee_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["mentor_id"],
            ["users.id"],
            name=op.f("fk_thank_you_video_invites_mentor_id_users"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["reviewed_by"],
            ["users.id"],
            name=op.f("fk_thank_you_video_invites_reviewed_by_users"),
            ondelete="SET NULL",
        ),
        sa.UniqueConstraint(
            "mentee_id", "campaign", name="uq_thank_you_video_invites_mentee_id_campaign"
        ),
        sa.UniqueConstraint("token_hash", name=op.f("uq_thank_you_video_invites_token_hash")),
        sa.CheckConstraint(
            "mentee_id <> mentor_id", name=op.f("ck_thank_you_video_invites_not_own_mentor")
        ),
        sa.CheckConstraint(
            _known("status", STATUSES), name=op.f("ck_thank_you_video_invites_status_is_known")
        ),
        sa.CheckConstraint(
            _known("video_provider", PROVIDERS),
            name=op.f("ck_thank_you_video_invites_video_provider_is_known"),
        ),
        sa.CheckConstraint(
            "octet_length(token_hash) = 32",
            name=op.f("ck_thank_you_video_invites_token_hash_length"),
        ),
        sa.CheckConstraint(
            "campaign <> ''", name=op.f("ck_thank_you_video_invites_campaign_not_empty")
        ),
        sa.CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name=op.f("ck_thank_you_video_invites_duration_not_negative"),
        ),
        sa.CheckConstraint(
            "video_provider IS NOT NULL OR (video_upload_id IS NULL AND video_asset_id IS NULL "
            "AND video_playback_id IS NULL)",
            name=op.f("ck_thank_you_video_invites_video_ids_have_provider"),
        ),
        sa.CheckConstraint(
            "(consent_at IS NULL) = (consent_version IS NULL)",
            name=op.f("ck_thank_you_video_invites_consent_with_version"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('uploaded', 'approved', 'rejected') "
            "OR (consent_at IS NOT NULL AND video_provider IS NOT NULL)",
            name=op.f("ck_thank_you_video_invites_clip_has_consent_and_host"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved', 'rejected') OR reviewed_at IS NOT NULL",
            name=op.f("ck_thank_you_video_invites_review_has_time"),
        ),
    )
    op.create_index(
        "ix_thank_you_video_invites_mentor_status",
        "thank_you_video_invites",
        ["mentor_id", "status"],
    )
    # Has ``updated_at``, so it gets the trigger that keeps it moving.
    op.execute(
        "CREATE TRIGGER trg_set_updated_at BEFORE UPDATE ON thank_you_video_invites "
        "FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
    )


def downgrade() -> None:
    """Drop the table; no invite has been sent while nothing reads it."""
    op.execute("SET lock_timeout = '3s'")
    op.drop_index("ix_thank_you_video_invites_mentor_status", table_name="thank_you_video_invites")
    op.drop_table("thank_you_video_invites")
