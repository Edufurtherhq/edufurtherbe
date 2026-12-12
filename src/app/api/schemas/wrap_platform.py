"""The Platform wrap, the platform's own year (decision 379, PRD 32; the
frontend's `WirePlatformWrap`, field for field).

**An allowlist**, the same in the app and on the public link: counts, country
counts, the team's words, and each letter mentor's first name, country and
photo. No mentee's name or id anywhere; on the public link no reviewer's
first name either, and only mentors whose profile is public. Months are 1-12,
weekdays ISO 1 (Monday) to 7, percentages 0-100; absent text is null.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.api.schemas.wraps import WrapEditionRead, WrapQuoteRead, WrapRatingRead, WrapTopicRead

__all__ = ["PlatformWrapRead"]


class _Attrs(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class PlatformYearRead(_Attrs):
    year: int
    sessions: int = Field(description="Held that year.")
    sessions_booked: int = Field(description="Requested that year.")


class PlatformCountryRead(_Attrs):
    code: str = Field(description="ISO 3166-1 alpha-2.")
    name: str
    mentees: int


class PlatformFiguresRead(_Attrs):
    mentees: int = Field(description="Distinct mentees with a held session.")
    mentors: int = Field(description="Mentors with a held session: the letters' audience.")
    pairs: int = Field(description="Distinct mentor-mentee pairs.")
    minutes: int
    sessions: int = Field(description="Held: completed sessions.")
    sessions_booked: int = Field(description="Every session requested in the window.")
    avg_session_minutes: int = Field(description="0 with no sessions.")
    share_of_all_time_pct: int = Field(
        description="sessions_booked over every session ever requested, 0-100."
    )
    booked_by_year: list[PlatformYearRead] = Field(description="Every year with any, oldest first.")
    months: list[int] = Field(description="12 entries of held sessions, January first.")
    weekdays: list[int] = Field(description="7 entries of held sessions, Monday first.")
    busiest_month: int | None = Field(description="1-12; null with no sessions.")
    favourite_day: int | None = Field(description="ISO weekday 1-7; null with no sessions.")
    favourite_day_pct: int
    topics: list[WrapTopicRead] = Field(description="At most 6, most first.")
    origins: list[PlatformCountryRead] = Field(description="At most 7, most first.")
    destinations: list[PlatformCountryRead] = Field(description="At most 5, most first.")
    rating: WrapRatingRead | None = Field(description="Null with no review in the window.")


class PlatformMentorRead(BaseModel):
    first_name: str
    country_code: str | None = Field(description="Where they live now.")
    country_name: str | None
    avatar_url: str | None


class PlatformShippedRead(BaseModel):
    icon: str
    name: str


class PlatformContentRead(BaseModel):
    wins: int | None
    wins_line: str | None
    shipped_period: str | None = Field(description='The Shipped kicker, e.g. "Aug - Nov 2026".')
    journeys_line: str | None = Field(description="Null: the app's neutral line.")
    shipped: list[PlatformShippedRead] = Field(description="At most 10.")
    quotes: list[WrapQuoteRead] = Field(
        description="At most 3, the team's order; first_name null on the public link."
    )


class PlatformWrapRead(BaseModel):
    edition: WrapEditionRead
    figures: PlatformFiguresRead
    mentors: list[PlatformMentorRead] = Field(
        description=(
            "Those with a photo first, then by first name; public link: public profiles only."
        )
    )
    content: PlatformContentRead
