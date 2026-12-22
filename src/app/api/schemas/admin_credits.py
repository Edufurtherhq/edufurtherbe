"""What an admin sends to grant credits, and what comes back.

**Bounds live here, at the edge**, before the domain sees anything. The writer
refuses an over-cap quantity too — that is the rule's home — but a request
carrying five hundred should be answered by a validation error naming the field
rather than by a domain exception naming a constant.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.api.schemas.common import CoverArtField, Normalised
from app.api.schemas.user import CreditsRead
from app.domain.credit_log import CreditEntryKind, RefundReason
from app.domain.enums import CoverColor
from app.domain.names import joined_name

__all__ = [
    "AdminCreditGrantRead",
    "AdminCreditGrantWrite",
    "AdminGrantHistoryRead",
    "AdminMenteeCreditsRead",
    "AdminMenteeRead",
    "CreditEntryRead",
    "CreditPartyRead",
    "CreditRulesRead",
    "EntryMenteeRead",
]

#: How many people one request may credit.
#:
#: **A bound on the blast radius, not a product rule.** An outage costs a cohort
#: and the real batches are tens, not thousands; a request naming ten thousand
#: users is far more likely to be a mistake than an intention, and it would hold
#: a transaction open long enough to matter.
MAX_RECIPIENTS = 500


class AdminCreditGrantWrite(Normalised):
    """One admin action: this many credits, to these people, optionally why."""

    model_config = ConfigDict(extra="forbid")

    #: Deduplicated by the writer rather than here, so a caller who sends the
    #: same id twice is not refused over something harmless — they are credited
    #: once and the response says so.
    user_ids: list[UUID] = Field(min_length=1, max_length=MAX_RECIPIENTS)

    #: The upper bound is the configured monthly grant, which this cannot state
    #: statically — the writer holds it, and the OpenAPI description renders it.
    quantity: int = Field(ge=1)

    #: Why, in the admin's own words, or nothing. **Optional deliberately**: an
    #: admin may credit people who never complained — goodwill after an outage
    #: reaches a cohort, not a queue of requests — and requiring prose for that
    #: is how a field fills with "goodwill".
    note: str | None = Field(default=None, max_length=1000)


class AdminCreditGrantRead(BaseModel):
    """What landed, and who could not be found.

    **`unresolved` is named rather than counted.** An admin who asked for six and
    credited five needs the sixth id to go and look at it; a number tells them
    only that something went wrong, which is the note `report_unresolved` already
    makes for the ETL.
    """

    granted: list[UUID]
    unresolved: list[UUID]
    quantity: int


class AdminGrantHistoryRead(BaseModel):
    """One past grant, as an audit reads it.

    **Granted *and* remaining**, because they answer different questions. "We
    gave them three" and "they still have three" are not the same fact, and a
    history showing only the first cannot say whether a goodwill gesture ever
    reached anybody — or whether it expired unspent, which is the outcome worth
    knowing about.

    Both parties are named. `granted_by` is the whole point of the table, and
    the recipient's name is what makes a page of ids readable at all.
    """

    id: UUID
    created_at: datetime
    note: str | None

    user_id: UUID
    recipient_name: str

    granted_by: UUID
    granted_by_name: str

    quantity_granted: int
    quantity_remaining: int
    expires_at: datetime | None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> AdminGrantHistoryRead:
        """**Full names, not the initial the public pages use.**

        `list_mentor_reviews` gives a first name and an initial because a
        stranger is reading it. This is an admin auditing who was credited, and
        an audit that cannot tell two people apart is not one.
        """
        return cls(
            id=row["id"],
            created_at=row["created_at"],
            note=row["note"],
            user_id=row["user_id"],
            recipient_name=joined_name(row["recipient_first_name"], row["recipient_last_name"]),
            granted_by=row["granted_by"],
            granted_by_name=joined_name(row["granted_by_first_name"], row["granted_by_last_name"]),
            quantity_granted=row["quantity_granted"],
            quantity_remaining=row["quantity_remaining"],
            expires_at=row["expires_at"],
        )


class AdminMenteeRead(BaseModel):
    """A mentee as the admin Credits page lists them, with the card's own credit
    block: the same `CreditsRead` as `GET /me`, from the same reader."""

    user_id: UUID
    first_name: str | None = None
    last_name: str | None = None
    email: str
    avatar_url: str | None = None
    cover_color: CoverColor | None = None
    cover_art: CoverArtField
    credits: CreditsRead


class CreditPartyRead(BaseModel):
    """A person an entry names. Both names are null when they deleted their
    account (decision 212); the entry stays."""

    first_name: str | None = None
    last_name: str | None = None


class EntryMenteeRead(CreditPartyRead):
    """Whose balance moved. The id is always there, so the log can open their panel."""

    user_id: UUID


class CreditEntryRead(BaseModel):
    """One movement of one mentee's balance (decision 299)."""

    id: UUID
    at: datetime
    #: Signed: `-1` spends, `+2` credits.
    change: int
    #: The mentee's ledger total after this entry.
    balance_after: int
    kind: CreditEntryKind
    #: Why a refund was paid; null on every other kind.
    refund_reason: RefundReason | None = None
    mentee: EntryMenteeRead
    #: The session's mentor, on a booking or a refund; null otherwise.
    mentor: CreditPartyRead | None = None
    #: Who granted it, on an `admin_grant`; null otherwise.
    admin: CreditPartyRead | None = None
    #: The admin's reason, on an `admin_grant`; null when they gave none.
    note: str | None = None

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> CreditEntryRead:
        return cls(
            id=row["id"],
            at=row["created_at"],
            change=row["delta"],
            balance_after=row["balance_after"],
            kind=row["kind"],
            refund_reason=row["refund_reason"],
            mentee=EntryMenteeRead(
                user_id=row["mentee_id"],
                first_name=row["mentee_first_name"],
                last_name=row["mentee_last_name"],
            ),
            mentor=(
                CreditPartyRead(
                    first_name=row["mentor_first_name"], last_name=row["mentor_last_name"]
                )
                if row["session_id"] is not None
                else None
            ),
            admin=(
                CreditPartyRead(
                    first_name=row["admin_first_name"], last_name=row["admin_last_name"]
                )
                if row["admin_id"] is not None
                else None
            ),
            note=row["note"],
        )


class AdminMenteeCreditsRead(BaseModel):
    """One mentee's panel: who they are, their balance, and their newest entries."""

    mentee: AdminMenteeRead
    history: list[CreditEntryRead]
    history_next_cursor: str | None = Field(
        default=None,
        description=(
            "Pass as `cursor`, with `mentee_id`, to `GET /admin/credit-log` for older "
            "entries. Opaque. `null` means `history` is the whole ledger."
        ),
    )


class CreditRulesRead(BaseModel):
    """The credit rules the server runs on, read-only: what each credit level
    pays a month (decision 308)."""

    #: Level 1: a mentee who finished onboarding, each month.
    starter: int
    #: Level 2: plus a session attended or an invite of theirs qualified
    #: (decision 370), each month. Named for the invite, as its setting is.
    #: Optional in the spec because it was added after the other two; always sent.
    invited: int | None = None
    #: Level 3: invited and attended a session (the unlock), each month.
    monthly: int
