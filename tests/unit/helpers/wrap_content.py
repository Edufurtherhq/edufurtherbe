"""What `test_wrap_content.py` shares with other test modules."""

from typing import Any
from uuid import uuid4

import pytest
from tests.unit.helpers.wrap_scenes import ACTIVE, GOODNESS

from app.domain.wrap_content import (
    ContentError,
    LetterValues,
    parse_file,
)

MENTOR = uuid4()


QUOTES = [str(uuid4()) for _ in range(4)]


def a_file() -> dict[str, Any]:
    """The PRD's example file, Goodness's entry."""
    return {
        "edition": "mentor_2026",
        "content_version": 1,
        "defaults": {
            "comparison": {
                "closing": "Time you could have spent in {comparison_count} {comparison_unit} "
                "of your own.",
            },
            "goals_step": {"mentees": 1, "hours": 5, "sessions": 1},
            "letter": [
                "To whom it may concern,",
                "It is my privilege to recommend {first_name}, here since "
                "{member_since_month_year}.",
                "{first_name} gave {mentees} students {minutes} minutes.",
            ],
            "ps": "P.S. In 2027 {first_name} plans {goals.sessions} sessions.",
            "carousel_post": "EduFurther wrote me a letter. {profile_link}",
            "banner_body": "EduFurther wrote you a letter of recommendation.",
        },
        "mentors": [
            {
                "mentor_id": str(MENTOR),
                "quote_review_ids": QUOTES[:3],
                "carousel_quote_review_id": QUOTES[0],
                "personal_line": "Your notes became the draft three mentees took.",
            }
        ],
        "platform": {"wins": 8, "wins_line": "Eight futures.", "quote_review_ids": [QUOTES[3]]},
    }


def refused(raw: Any) -> list[str]:
    with pytest.raises(ContentError) as caught:
        parse_file(raw, edition="mentor_2026")
    return caught.value.problems


LETTER = LetterValues(
    first_name="Goodness",
    figures=GOODNESS,
    member_since=(2024, 9),
    profile_link="https://app.example.test/mentors/goodness",
    doc=ACTIVE,
)
