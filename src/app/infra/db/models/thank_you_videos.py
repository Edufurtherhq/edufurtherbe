"""Thank-you video invites: one per mentee per campaign (decision 372).

The row is the mentee's one-time link, their consent, the clip on the video host
and marketing's review. The link's token is never stored, only its digest. The
clip's ids are named for no provider; ``video_provider`` says which host they
belong to. Deleting either person deletes the row, and so does account purge,
which deletes the clip on the host first (`account_purge`).
"""

import datetime
import uuid

from sqlalchemy import (
    TIMESTAMP,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import BYTEA
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import ThankYouInviteStatus, UploadRefusal, VideoProvider
from app.domain.thank_you_videos import REVIEW_REASON_MAX_LENGTH, TOKEN_HASH_BYTES
from app.infra.db.base import Base, TimestampMixin
from app.infra.db.types import check_is_known, sql_values, str_enum

#: A clip past the invite, and a clip an admin has decided: rendered into the
#: CHECKs below from the enum, in the order the constraints were created.
_PAST_THE_INVITE = (
    ThankYouInviteStatus.UPLOADED,
    ThankYouInviteStatus.APPROVED,
    ThankYouInviteStatus.REJECTED,
)
_REVIEWED = (ThankYouInviteStatus.APPROVED, ThankYouInviteStatus.REJECTED)


class ThankYouVideoInvite(TimestampMixin, Base):
    """One mentee's invite to thank one mentor, and what became of it."""

    __tablename__ = "thank_you_video_invites"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    #: Which campaign, e.g. ``thank-you-2026``, so a later year reuses the table.
    campaign: Mapped[str] = mapped_column(Text, nullable=False)
    mentee_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    mentor_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: SHA-256 of the link's token; the token itself is never stored.
    token_hash: Mapped[bytes] = mapped_column(BYTEA, nullable=False, unique=True)
    expires_at: Mapped[datetime.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    status: Mapped[ThankYouInviteStatus] = mapped_column(
        str_enum(ThankYouInviteStatus), nullable=False, server_default=text("'invited'")
    )
    #: When the mentee ticked the consent box, and which wording they agreed to.
    consent_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    consent_version: Mapped[str | None] = mapped_column(Text)
    video_provider: Mapped[VideoProvider | None] = mapped_column(str_enum(VideoProvider))
    video_upload_id: Mapped[str | None] = mapped_column(Text)
    video_asset_id: Mapped[str | None] = mapped_column(Text)
    video_playback_id: Mapped[str | None] = mapped_column(Text)
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    #: The marketing reviewer; kept as a fact about the review if they leave.
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="SET NULL")
    )
    reviewed_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    #: The reviewer's optional reason for the current verdict; may name people,
    #: so never logged.
    review_reason: Mapped[str | None] = mapped_column(Text)
    #: When an admin last reminded the mentee; the automation's own reminders
    #: are derived (`domain.thank_you_reminders.last_reminded_at`).
    reminded_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    #: Why the last upload's clip was refused and deleted at the host, for the
    #: invite page; cleared when a new upload starts or a clip is recorded.
    upload_refusal: Mapped[UploadRefusal | None] = mapped_column(str_enum(UploadRefusal))

    __table_args__ = (
        # Mentee first, so the purge's and the cascade's deletes by mentee use it.
        UniqueConstraint(
            "mentee_id", "campaign", name="uq_thank_you_video_invites_mentee_id_campaign"
        ),
        CheckConstraint("mentee_id <> mentor_id", name="not_own_mentor"),
        CheckConstraint(check_is_known("status", ThankYouInviteStatus), name="status_is_known"),
        CheckConstraint(
            check_is_known("video_provider", VideoProvider), name="video_provider_is_known"
        ),
        CheckConstraint(
            check_is_known("upload_refusal", UploadRefusal), name="upload_refusal_is_known"
        ),
        CheckConstraint(f"octet_length(token_hash) = {TOKEN_HASH_BYTES}", name="token_hash_length"),
        CheckConstraint("campaign <> ''", name="campaign_not_empty"),
        CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0", name="duration_not_negative"
        ),
        # A clip's ids always name the host they belong to.
        CheckConstraint(
            "video_provider IS NOT NULL OR (video_upload_id IS NULL AND video_asset_id IS NULL "
            "AND video_playback_id IS NULL)",
            name="video_ids_have_provider",
        ),
        # Consent comes with the wording it was given to.
        CheckConstraint(
            "(consent_at IS NULL) = (consent_version IS NULL)", name="consent_with_version"
        ),
        # A clip past the invite always has the mentee's consent and its host, so
        # no writer can approve a clip nobody agreed to (decision 372).
        CheckConstraint(
            f"status NOT IN ({sql_values(_PAST_THE_INVITE)}) "
            "OR (consent_at IS NOT NULL AND video_provider IS NOT NULL)",
            name="clip_has_consent_and_host",
        ),
        # A review always says when it happened.
        CheckConstraint(
            f"status NOT IN ({sql_values(_REVIEWED)}) OR reviewed_at IS NOT NULL",
            name="review_has_time",
        ),
        CheckConstraint(
            "review_reason IS NULL OR char_length(review_reason) "
            f"BETWEEN 1 AND {REVIEW_REASON_MAX_LENGTH}",
            name="review_reason_length",
        ),
        # Reviewers list one mentor's clips by status.
        Index("ix_thank_you_video_invites_mentor_status", "mentor_id", "status"),
    )
