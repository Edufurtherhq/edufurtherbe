"""`domain.wrap_letters`: which editions a request sees, and what a quiz
answer and next year's goals must be (decision 379)."""

from __future__ import annotations

import pytest

from app.domain.enums import WrapStatus
from app.domain.wrap_figures import GoalValues
from app.domain.wrap_letters import check_goals, quiz_answer, visible
from app.domain.wraps import WrapRuleError


@pytest.mark.parametrize(
    ("status", "preview", "seen"),
    [
        (WrapStatus.LIVE, False, True),
        (WrapStatus.ARCHIVED, False, True),
        (WrapStatus.PREVIEW, False, False),
        (WrapStatus.PREVIEW, True, True),
        (WrapStatus.DRAFT, True, False),
        (WrapStatus.DRAFT, False, False),
    ],
)
def test_an_edition_is_seen_live_or_archived_and_in_preview_only_by_a_preview(
    status: WrapStatus, preview: bool, seen: bool
) -> None:
    assert visible(status, in_preview=preview) is seen


@pytest.mark.parametrize(
    ("scene", "answer"),
    [("minutes", 0), ("minutes", 1_000_000), ("rhythm", 1), ("rhythm", 7), ("topics", "test-prep")],
)
def test_a_quiz_answer_that_fits_its_scene_is_kept(scene: str, answer: int | str) -> None:
    assert quiz_answer(scene, answer) == answer


@pytest.mark.parametrize(
    ("scene", "answer", "reason"),
    [
        ("reach", 3, "has no quiz"),
        ("minutes", -1, "0 to 1000000"),
        ("minutes", 1_000_001, "0 to 1000000"),
        ("minutes", True, "whole number"),
        ("minutes", "90", "whole number"),
        ("rhythm", 0, "1 to 7"),
        ("rhythm", 8, "1 to 7"),
        ("topics", 3, "slug"),
        ("topics", "Test Prep", "slug"),
        ("topics", "x" * 65, "slug"),
    ],
)
def test_a_quiz_answer_that_does_not_fit_is_refused(
    scene: str, answer: object, reason: str
) -> None:
    with pytest.raises(WrapRuleError, match=reason):
        quiz_answer(scene, answer)


def test_goals_at_their_limits_are_kept() -> None:
    assert check_goals({"mentees": 1, "hours": 500, "sessions": 300}) == GoalValues(1, 500, 300)


def test_every_goal_outside_its_limits_is_named() -> None:
    with pytest.raises(WrapRuleError) as refused:
        check_goals({"mentees": 201, "hours": 4, "sessions": True})

    assert str(refused.value) == (
        "mentees must be 1 to 200; hours must be 5 to 500; sessions must be 1 to 300"
    )
