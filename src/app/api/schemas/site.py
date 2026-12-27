"""What the public site reads (PRD 36): counts, never a person."""

from __future__ import annotations

import datetime as dt

from pydantic import BaseModel, Field

__all__ = ["SiteStatsRead"]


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
