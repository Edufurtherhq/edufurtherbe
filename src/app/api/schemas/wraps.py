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
from app.domain.wrap_topics import CANONICAL_TOPICS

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
    archetype_icon: str | None = Field(
        description="A Material Symbols name; null when the letter has no archetype."
    )
    archetype_key: str | None = Field(
        description="The letter's archetype key, as `content.archetype.key`; null when the "
        "letter has no archetype."
    )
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
    member_since: dt.date = Field(
        description="When they began mentoring: their first approval, else when the account "
        "was made. The joining stamp and `all_time.months` count from the same date."
    )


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
    months: int = Field(description="Whole months since `mentor.member_since`.")
    mentees: int
    sessions: int


class WrapTopicRead(_Attrs):
    slug: str
    display_name: str
    pct: int


class WrapRatingRead(_Attrs):
    value: float = Field(description="Out of 5, one decimal.")
    count: int


class WrapTopTopicRead(_Attrs):
    key: str = Field(description="One of `topic_options`' keys.")
    display_name: str
    sessions: int


class WrapTopicOptionRead(BaseModel):
    key: str
    display_name: str


def _topic_options() -> list[WrapTopicOptionRead]:
    return [WrapTopicOptionRead(key=t.key, display_name=t.display_name) for t in CANONICAL_TOPICS]


class WrapFiguresRead(_Attrs):
    """The year's numbers, counted live, over completed sessions only (owner,
    15 Dec): every count here, the months, weekdays, dates and all time too."""

    sessions: int
    minutes: int
    mentees: int
    returning: int = Field(description="Mentees with 2 or more completed sessions this year.")
    all_time: WrapAllTimeRead
    months: list[int] = Field(description="12 entries, January first.")
    active_months: int
    busiest_month: int = Field(description="1-12.")
    favourite_day: int = Field(
        description="ISO weekday 1-7; a tie takes the latest tied session's day."
    )
    favourite_day_pct: int
    weekdays: list[int] = Field(description="7 entries, Monday first.")
    share_pct: float | None = Field(
        description="One decimal; null when hidden (under 5, or a light-tier mentor)."
    )
    top_pct: None = Field(
        default=None,
        description="Always null since 12 Dec: the letter compares no mentor with another.",
    )
    topics: list[WrapTopicRead] = Field(description="At most 5.")
    rating: WrapRatingRead | None
    no_show_sessions: int = Field(
        default=0,
        deprecated=True,
        description="Always 0 since 15 Dec (completed sessions only); removed once the "
        "frontend stops reading it.",
    )
    first_session_date: dt.date | None = Field(
        description="The mentor's first session ever, in their time zone."
    )
    session_dates: list[dt.date] = Field(
        description="Each session's date this year in the mentor's time zone, earliest first."
    )
    top_topic: WrapTopTopicRead | None = Field(
        description="The canonical topic with the most completed sessions; null with none."
    )
    topic_options: list[WrapTopicOptionRead] = Field(
        default_factory=_topic_options,
        description="Every canonical topic, in the goal quiz's order.",
    )


class WrapTravelRead(_Attrs):
    route: Literal["lagos_accra", "lagos_london", "round_trip"]
    count: int = Field(
        description="Trips the year's minutes would fly: one-way trips for `lagos_accra` "
        "(about 1 hour) and `lagos_london` (about 6.5 hours), round trips (13 hours) for "
        "`round_trip`; rounded half up, at least 1."
    )
    almost: bool = Field(description='`count` was rounded up: say "almost".')


class WrapRulesRead(_Attrs):
    """The slide rules the app follows; the scenes list already applies the rest."""

    minutes_guess: bool = Field(
        description="True on every letter; the slider in `content.quiz_minutes` is "
        "scaled to the mentor's own minutes."
    )
    day_guess: bool = Field(
        description="False under 3 sessions or under 2 on the top day: state the day."
    )
    month_view: Literal["bars", "calendar"] = Field(
        description="Calendar at 4 active months or fewer."
    )
    mentees_view: Literal["icons", "cards"] = Field(description="Cards at 6 mentees or fewer.")
    show_all_time_mentees: bool = Field(description="True on every letter.")
    show_all_time_sessions: bool = Field(description="True on every letter.")
    travel: WrapTravelRead | None = Field(description="Null under 120 minutes.")


class WrapReviewRead(_Attrs):
    """A published review with words, and its reviewer's first name."""

    id: str = Field(description="The review's id, as `content.quotes` name reviews.")
    text: str
    stars: float | None = Field(description="Its rating out of 5.")
    written_on: dt.date
    mentee_first_name: str | None = Field(
        description="The reviewer's first name, as on the public profile; null once "
        "they left or have none. For the private letter only."
    )
    recommend_score: int | None = Field(
        default=None,
        description="The reviewer's \"would you recommend\" answer, 1-10, as the card's "
        '"Recommends 10/10" shows it; null where none is known.',
    )


class WrapArchetypeRead(BaseModel):
    """Computed from the year; the designer's words."""

    key: str = Field(
        description="anchor, trusted_guide, steady_hand, all_rounder (active); "
        "wordsmith, pathfinder (light)."
    )
    name: str
    line: str
    icon: str = Field(description="A Material Symbols name.")


class WrapStampRead(BaseModel):
    """A computed badge: slot 1 joining, 2 activity, 3 day. The day stamp
    names a part of the week, so it is earned when every day tied for the
    most sessions earns the same one (9 Saturdays and 9 Sundays: Weekend
    Hero), from 3 sessions in the year; otherwise it is left out, so a letter
    carries 2 or 3."""

    slot: int = Field(ge=1, le=3)
    key: str = Field(
        description="joining: founding_mentor, early_believer, class_of; activity: "
        "first_light, mid_year_mover, momentum_maker; day: week_opener, midweek_mvp, "
        "friday_finisher, weekend_hero."
    )
    category: Literal["joining", "activity", "day"]
    name: str
    sub: str = Field(
        description='The period, en-dashed: "Joined 2026", "Aug\u2013Dec", "Tue\u2013Thu".'
    )
    caption_1: str
    caption_2: str | None
    icon: str | None = Field(description="A Material Symbols name.")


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

    archetype: WrapArchetypeRead | None = Field(
        description="Null for a light-tier mentor with no mapped topic: skip the reveal."
    )
    stamps: list[WrapStampRead]
    letter: list[str] = Field(
        description="Paragraphs; the personal line is the third, then any closing "
        "sentences the mentor earns. Within `body_max_words` words."
    )
    body_max_words: int = Field(description="The letter body's word limit, P.S. excluded.")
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
    tier: Literal["active", "light"] = Field(
        description="Active at 11 sessions or more. Never shown to the mentor."
    )
    rules: WrapRulesRead
    reviews: list[WrapReviewRead] = Field(
        description=(
            "Up to 4 written reviews: the team's picks in their order, else the newest "
            "of 6 words or more. Empty drops the reviews scene."
        )
    )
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
