"""What `test_wrap_scenes.py` shares with other test modules."""

import datetime as dt
from dataclasses import replace

from app.domain.wrap_badges import ANCHOR, Rules, WrapDoc
from app.domain.wrap_figures import (
    AllTime,
    LetterFigures,
    Rating,
    TopicShare,
    TopTopic,
    WrittenReview,
)

REVIEW = WrittenReview(
    id="r1", text="Thank you.", stars=5.0, written_on=dt.date(2026, 3, 2), mentee_first_name="Ada"
)


GOODNESS = LetterFigures(
    sessions=36,
    minutes=2160,
    mentees=21,
    returning=6,
    all_time=AllTime(months=27, mentees=50, sessions=96),
    months=[3, 11, 3, 2, 0, 2, 2, 3, 3, 3, 2, 2],
    active_months=11,
    busiest_month=2,
    favourite_day=3,
    favourite_day_pct=33,
    weekdays=[6, 5, 12, 5, 4, 2, 2],
    share_pct=33.6,
    topics=[TopicShare("document-preparation", "Document preparation", 42)],
    rating=Rating(value=5.0, count=4, all_top=True),
    top_topic=TopTopic("document-preparation", "Document preparation", 15),
    reviews=[REVIEW],
)


#: A light year: four sessions, two mentees, no review, under the share floor.
MUHAMMAD = replace(
    GOODNESS,
    sessions=4,
    mentees=2,
    returning=1,
    months=[0, 0, 0, 0, 1, 0, 0, 0, 2, 1, 0, 0],
    active_months=3,
    share_pct=None,
    rating=None,
    reviews=[],
)


RULES = Rules(
    minutes_guess=True,
    day_guess=True,
    month_view="bars",
    mentees_view="icons",
    show_all_time_mentees=True,
    show_all_time_sessions=True,
    travel=None,
)


ACTIVE = WrapDoc(tier="active", archetype=ANCHOR, stamps=[], rules=RULES)


LIGHT = replace(ACTIVE, tier="light")
