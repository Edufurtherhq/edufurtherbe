"""What the public site reads and sends (PRD 36): counts, quotes already public,
and its forms."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from app.api.schemas.common import LinkedInWrite, Normalised, WrittenEmail
from app.domain.enums import SiteRequestKind
from app.domain.text import one_line

__all__ = ["SiteRequestWrite", "SiteReviewRead", "SiteStatsRead"]


class SiteStatsRead(BaseModel):
    """Raw numbers, all time; the site rounds and words them."""

    community_members: int = Field(description="Accounts not deleted, internal ones left out.")
    mentoring_minutes: int = Field(description="Minutes of the held sessions.")
    sessions_held: int
    mentees_helped: int = Field(description="Distinct mentees with a held session.")
    average_rating: float | None = Field(
        description="Mean rating of mentors' published reviews, 1 to 5, to one decimal; "
        "null with none."
    )
    rating_count: int = Field(description="The reviews behind `average_rating`.")
    origin_countries: int = Field(description="Where the helped mentees come from.")
    goal_countries: int = Field(description="Where the helped mentees want to study.")
    mentor_universities: int = Field(
        description="Catalogue schools on approved, listed mentors' profiles, each once."
    )
    mentor_countries: int = Field(
        description="Primary study countries of approved, listed mentors, each once."
    )
    as_of: dt.datetime = Field(description="When these were counted.")


class SiteReviewRead(BaseModel):
    """One quote. **Never a surname**: the author is a first name and at most
    an initial, as on every review the public can read."""

    id: UUID
    quote: str = Field(description="The review's public words, whole.")
    author: str = Field(description='"Racheal A.", or the first name alone.')
    mentor_first_name: str
    mentor_handle: str = Field(description="For the mentor's public profile link.")
    mentor_institution: str | None = Field(description="Their highest qualification's school.")
    topic: str | None = Field(
        description="The first service offering the session was about; null when it had none."
    )

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> SiteReviewRead:
        first = row["author_first_name"].strip()
        initial = row["author_last_initial"]
        offerings = row["service_offerings"]
        return cls(
            id=row["id"],
            quote=row["quote"],
            author=f"{first} {initial}." if initial else first,
            mentor_first_name=row["mentor_first_name"].strip(),
            mentor_handle=row["mentor_handle"],
            mentor_institution=row["mentor_institution"],
            topic=offerings[0]["display_name"] if offerings else None,
        )


#: One line of text: a name goes into an email's subject.
_Line = AfterValidator(one_line)
_Name = Annotated[str, Field(max_length=120), _Line]
_Organization = Annotated[str, Field(max_length=160), _Line]


class _SiteForm(Normalised):
    """What every form carries: its kind, who to answer, and the trap."""

    model_config = ConfigDict(extra="forbid")

    kind: SiteRequestKind
    website: str | None = Field(
        default=None,
        max_length=2000,
        description="Hidden on the form. A person leaves it empty; a filled one is "
        "answered as usual and dropped.",
    )

    @property
    def contact_email(self) -> str:
        raise NotImplementedError

    def answers(self) -> dict[str, Any]:
        """The form's own fields that were given, as they are stored."""
        return self.model_dump(mode="json", exclude={"kind", "website"}, exclude_none=True)


class PartnerRequestWrite(_SiteForm):
    kind: Literal[SiteRequestKind.PARTNER]
    name: _Name
    organization: _Organization
    work_email: WrittenEmail
    partnership_kind: Literal["university", "scholarship", "organization", "other"]
    message: str = Field(max_length=2000)

    @property
    def contact_email(self) -> str:
        return self.work_email


class NominationWrite(_SiteForm):
    """Somebody suggesting a mentor. The nominee is reachable one way at least."""

    kind: Literal[SiteRequestKind.NOMINATION]
    nominator_name: _Name
    nominator_email: WrittenEmail
    nominee_name: _Name
    nominee_email: WrittenEmail | None = None
    nominee_linkedin: LinkedInWrite = Field(
        default=None,
        validate_default=True,
        description="Their linkedin.com/in/ link; stored in one form. Required without "
        "`nominee_email`.",
    )
    nominee_school: _Organization | None = None
    nominee_agreed: bool = Field(description="Whether the nominee knows and agreed.")

    @property
    def contact_email(self) -> str:
        return self.nominator_email

    @field_validator("nominee_linkedin")
    @classmethod
    def _reachable(cls, value: str | None, info: ValidationInfo) -> str | None:
        """On the field, so the error names one the form has. An email refused on
        its own account is not in `info.data`, and is reported once."""
        if value is None and info.data.get("nominee_email", "refused") is None:
            raise ValueError("give the nominee's email or LinkedIn")
        return value


class PaidInterestWrite(_SiteForm):
    kind: Literal[SiteRequestKind.PAID_INTEREST]
    name: _Name
    email: WrittenEmail
    reason: str | None = Field(default=None, max_length=500)

    @property
    def contact_email(self) -> str:
        return self.email


SiteRequestWrite = Annotated[
    PartnerRequestWrite | NominationWrite | PaidInterestWrite, Field(discriminator="kind")
]
