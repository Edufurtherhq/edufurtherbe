"""A mentor's year-end wrap letter, as the app reads and writes it (decision
379; the frontend's `WireWrap*` types, field for field).

**An allowlist**: the mentor's own figures and words, and for each chosen
quote the review's text, its reviewer's first name and their recommend score.
No mentee id, surname or address; no other mentor's figure but the shares
they are compared on. Months are 1-12, weekdays ISO 1 (Monday) to 7, and
percentages 0-100.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import WrapKind

__all__ = [
    "WrapBannerRead",
    "WrapEditionSummaryRead",
    "WrapGoalsWrite",
    "WrapLetterRead",
    "WrapStatePatch",
    "WrapStateRead",
    "WrapsCurrentRead",
]


class _Attrs(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class WrapBannerRead(BaseModel):
    """The Home banner's words."""

    first_name: str
    archetype_icon: str = Field(description="A Material Symbols name.")
    body: str


class WrapEditionSummaryRead(BaseModel):
    """One edition the caller sees, and what Home needs from their letter."""

    key: str
    kind: WrapKind
    year: int
    design_version: str = Field(description="Picks the design the app renders.")
    entry_banner: bool = Field(description="Show the Home banner.")
    platform_wrap: bool = Field(description="Show the link to the platform's year.")
    platform_public_link: bool
    has_letter: bool = Field(description="The caller has a letter in this edition.")
    sealed: bool
    sealed_at: dt.datetime | None = Field(description="The slim bar hides 14 days after.")
    banner_dismissed: bool = Field(description='"Remind me later" was pressed.')
    banner: WrapBannerRead | None = Field(
        description="Set when the banner switch is on and the caller has a letter."
    )


class WrapsCurrentRead(BaseModel):
    """Every edition the caller sees; empty while wraps are switched off."""

    editions: list[WrapEditionSummaryRead]


class WrapFlagsRead(BaseModel):
    """The edition's switches the app acts on."""

    quizzes: bool
    goals: bool
    seal: bool
    quotes: bool
    music: bool
    auto_advance: bool
    slide_seconds: int = Field(ge=3, le=12, description="Seconds a scene plays; default 6.")
    letter_download: bool
    carousel_download: bool
    platform_wrap: bool
    platform_public_link: bool


class WrapEditionRead(BaseModel):
    key: str
    year: int
    design_version: str
    window_start: dt.datetime
    window_end: dt.datetime
    letter_date: dt.datetime = Field(description="The date the letter is written on.")
    flags: WrapFlagsRead


class WrapMentorRead(BaseModel):
    first_name: str
    handle: str
    profile_url: str = Field(description="Their public profile, with the carousel's UTM tags.")
    member_since: dt.date


class WrapGoals(BaseModel):
    """Next year's goals."""

    mentees: int
    hours: int
    sessions: int


class WrapGoalsWrite(WrapGoals):
    """Next year's goals: mentees 1-200, hours 5-500, sessions 1-300."""

    model_config = ConfigDict(extra="forbid")


class WrapStateRead(BaseModel):
    """What the mentor did with their letter; every write answers it."""

    first_opened_at: dt.datetime | None
    last_scene_key: str | None
    banner_dismissed: bool
    goals: WrapGoals | None
    goals_set_at: dt.datetime | None
    ps: str | None = Field(description="The letter's P.S., filled once goals are set.")
    sealed_at: dt.datetime | None


class WrapAllTimeRead(_Attrs):
    months: int
    mentees: int
    sessions: int


class WrapTopicRead(_Attrs):
    slug: str
    display_name: str
    pct: int


class WrapRatingRead(_Attrs):
    value: float = Field(description="Out of 5, one decimal.")
    count: int


class WrapFiguresRead(_Attrs):
    """The year's numbers, counted live."""

    sessions: int
    minutes: int
    mentees: int
    returning: int
    all_time: WrapAllTimeRead
    months: list[int] = Field(description="12 entries, January first.")
    active_months: int
    busiest_month: int = Field(description="1-12.")
    favourite_day: int = Field(description="ISO weekday 1-7.")
    favourite_day_pct: int
    weekdays: list[int] = Field(description="7 entries, Monday first.")
    share_pct: float | None = Field(description="One decimal; null when hidden (under 5).")
    top_pct: int | None = Field(description="Null when hidden (above 10).")
    topics: list[WrapTopicRead] = Field(description="At most 5.")
    rating: WrapRatingRead | None


class WrapArchetypeRead(BaseModel):
    name: str
    line: str
    icon: str


class WrapStampRead(BaseModel):
    slot: int = Field(ge=1, le=3)
    name: str
    sub: str
    caption_1: str
    caption_2: str | None
    icon: str | None


class WrapComparisonRead(BaseModel):
    unit_label: str
    unit_minutes: int
    count: int
    closing: str


class WrapQuizRead(BaseModel):
    min: int
    max: int
    step: int
    start: int
    tolerance: int


class WrapGoalLimitsRead(BaseModel):
    mentees: tuple[int, int]
    hours: tuple[int, int]
    sessions: tuple[int, int]


class WrapGoalsSetupRead(BaseModel):
    start: WrapGoals
    step: WrapGoals
    limits: WrapGoalLimitsRead


class WrapQuoteRead(BaseModel):
    """A review the team chose, still published."""

    review_id: str
    text: str
    first_name: str | None = Field(description="The reviewer's first name; never more.")
    recommend_score: int


class WrapContentRead(BaseModel):
    """The letter's words, every placeholder filled."""

    archetype: WrapArchetypeRead
    stamps: list[WrapStampRead]
    letter: list[str] = Field(description="Paragraphs; the personal line is the third.")
    comparison: WrapComparisonRead
    quiz_minutes: WrapQuizRead
    goals: WrapGoalsSetupRead
    carousel_post: str
    banner_body: str
    quotes: list[WrapQuoteRead] = Field(
        description="0-4 in the team's order; empty while quotes are switched off."
    )
    carousel_quote_review_id: str | None = Field(
        description="Carousel page 7's quote: one of `quotes`, or null for none."
    )


class WrapLetterRead(BaseModel):
    """One mentor's letter. Render only `scenes`, in their order."""

    edition: WrapEditionRead
    mentor: WrapMentorRead
    scenes: list[str]
    carousel_pages: list[str]
    figures: WrapFiguresRead
    content: WrapContentRead
    state: WrapStateRead


class WrapQuizAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scene_key: str
    answer: Annotated[int | str, Field(description="Minutes, a weekday 1-7, or a topic slug.")]


class WrapStatePatch(BaseModel):
    """Any of: the scene reached, one quiz answer, the banner dismissed."""

    model_config = ConfigDict(extra="forbid")

    last_scene_key: str | None = None
    quiz_answer: WrapQuizAnswer | None = None
    banner_dismissed: Literal[True] | None = Field(default=None, description="Only `true`.")
