"""What an invite looks like on the wire."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.schemas.common import StoredEmail, WrittenEmail
from app.domain.referrals import (
    HANDLE_MAX_LENGTH,
    HANDLE_MIN_LENGTH,
    MAX_CODE_LENGTH,
    handle_problem,
    normalise_handle,
)


class ReferralWrite(BaseModel):
    """Sending an invite.

    ``invitee_email`` is optional: a shared link has no addressee, and the code
    is what attributes an arrival either way.
    """

    model_config = ConfigDict(extra="forbid")

    invitee_email: WrittenEmail | None = None


class ReferralClaim(BaseModel):
    """Claiming an invite you arrived with."""

    model_config = ConfigDict(extra="forbid")

    #: Bounded so a claim cannot be used to probe with arbitrarily long input —
    #: the comment said so before the constraint did, which code review caught.
    #: Generated codes are 22 characters; the ceiling is generous rather than
    #: exact, because raising the entropy must not break existing clients.
    code: str = Field(min_length=1, max_length=MAX_CODE_LENGTH)


class ReferralRead(BaseModel):
    """One invite, and how far the person it named got.

    **No `status` field**, because there is no status column — it is derivable
    from the two timestamps, and publishing a computed one here would put the
    same rule in a third place. A client reads `signed_up_at` and
    `qualified_at`.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    #: Reported as stored (#321): validated when the invite was written.
    invitee_email: StoredEmail | None = None
    invited_at: datetime
    #: **Set when the invitee claims their code, not when they signed up.** This
    #: service never sees a signup — `users` rows come from the provisioning CLI
    #: and the ETL — so this is the first moment it can witness.
    signed_up_at: datetime | None = None
    #: Set when the invitee finishes onboarding: it pays the referrer's bonus,
    #: and opens their recurring grant once they have also attended a session
    #: as a mentee (decision 295).
    qualified_at: datetime | None = None


class ReferralClaimRead(BaseModel):
    """The invite you just claimed.

    Narrower than :class:`ReferralRead` on purpose: the claimant is not the
    referrer, and `invitee_email` and `qualified_at` are the referrer's view of
    their own funnel rather than anything the invitee is owed.
    """

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    code: str
    invited_at: datetime
    signed_up_at: datetime | None = None


class InviteLinkRead(BaseModel):
    """Your personal invite link (decision 254): its current code, and whether
    it works.

    The client composes the URL (`/invite/{code}`), so the backend publishes no
    host that differs per environment.
    """

    code: str
    #: False while you have revoked the link: its code resolves for nobody,
    #: and stays yours.
    active: bool


class InviteLinkActiveWrite(BaseModel):
    """Switching your personal link off (`false`) or on again (`true`)."""

    model_config = ConfigDict(extra="forbid")

    active: bool


class InviteLinkWrite(BaseModel):
    """Picking a handle for your personal link (decision 255).

    Lowercased, then judged by the domain's one rule (`handle_problem`):
    letters a-z, digits and single inner hyphens, within the domain's length
    bounds, and not a reserved word.
    """

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=MAX_CODE_LENGTH)

    @field_validator("code")
    @classmethod
    def judge(cls, value: str) -> str:
        handle = normalise_handle(value)
        problem = handle_problem(handle)
        if problem == "malformed":
            raise ValueError(
                f"a handle is {HANDLE_MIN_LENGTH} to {HANDLE_MAX_LENGTH} characters: "
                "lowercase letters, digits and single hyphens, not at either end"
            )
        if problem == "reserved":
            raise ValueError("that handle is reserved")
        return handle


class InviterRead(BaseModel):
    """Who sent the invite, as much as a signed-out page may show (decision 256).

    First name and photo only, by owner decision: no last name, id, email or
    handle.
    """

    first_name: str | None = None
    avatar_url: str | None = None


class InviteLookupRead(BaseModel):
    """What the `/invite/{code}` landing page may say about a code.

    ``inviter`` is ``null`` for every code that cannot be joined through, so the
    page renders without a name rather than an error.
    """

    inviter: InviterRead | None
