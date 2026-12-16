"""Each address's latest marketing email choice in Emailit (decision 382).

Emailit retries a webhook delivery, and a retry can land after a newer one, so
the webhook records the time of each choice and applies one only when it is
later than the last recorded for that address. The address is held only as its
SHA-256 (`domain.marketing_consent.address_hash`), never in the clear.
"""

import datetime
import hashlib
import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Uuid, text
from sqlalchemy.dialects.postgresql import BYTEA
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import MarketingChoice
from app.infra.db.base import Base, TimestampMixin
from app.infra.db.types import check_is_known, str_enum


class MarketingChoiceRecord(TimestampMixin, Base):
    """One address's latest choice and when Emailit says it was made."""

    __tablename__ = "marketing_choices"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    #: SHA-256 of the normalised address; the address itself is never stored.
    address_hash: Mapped[bytes] = mapped_column(BYTEA, nullable=False, unique=True)
    choice: Mapped[MarketingChoice] = mapped_column(str_enum(MarketingChoice), nullable=False)
    #: Emailit's time for the choice, not when we heard of it.
    chosen_at: Mapped[datetime.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)

    __table_args__ = (
        CheckConstraint(check_is_known("choice", MarketingChoice), name="choice_is_known"),
        CheckConstraint(
            f"octet_length(address_hash) = {hashlib.sha256().digest_size}",
            name="address_hash_length",
        ),
    )
