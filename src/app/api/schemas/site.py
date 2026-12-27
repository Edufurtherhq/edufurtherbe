"""What the public site reads (PRD 36): counts, and quotes already public."""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

__all__ = ["SiteReviewRead", "SiteStatsRead"]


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
        initial = (row["author_last_initial"] or "").strip()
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
