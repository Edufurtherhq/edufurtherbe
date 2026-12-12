"""What a mentor may do with their letter (decision 379, PRD 32 "API").

Pure rules for the `/api/v1/wraps` routes: which editions a request can see,
and what a quiz answer and next year's goals must look like. A broken rule is
`WrapRuleError`, which the routes answer `422`.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from app.domain.enums import WrapStatus
from app.domain.wrap_figures import GOAL_LIMITS, GoalValues
from app.domain.wraps import WrapRuleError

__all__ = [
    "QUIZ_SCENES",
    "SHOWN",
    "check_goals",
    "quiz_answer",
    "visible",
]

#: The statuses an edition's audience sees; ``preview`` is seen only through
#: an admin's preview of a member (PRD 27), ``draft`` by nobody.
SHOWN = frozenset({WrapStatus.LIVE, WrapStatus.ARCHIVED})

#: The scenes that ask a question, and what their answer is: the minutes
#: guessed, an ISO weekday, or a topic's slug.
QUIZ_SCENES = ("minutes", "rhythm", "topics")
_TOPIC = re.compile(r"[a-z0-9-]{1,64}")
_MAX_MINUTES = 1_000_000


def visible(status: WrapStatus, *, in_preview: bool) -> bool:
    """Whether a request sees an edition in ``status``."""
    return status in SHOWN or (in_preview and status is WrapStatus.PREVIEW)


def quiz_answer(scene_key: str, answer: object) -> int | str:
    """``answer`` checked for ``scene_key``'s quiz; `WrapRuleError` if it is
    not a quiz scene or the answer does not fit it."""
    if scene_key not in QUIZ_SCENES:
        raise WrapRuleError(f"{scene_key!r} has no quiz; quizzes are {', '.join(QUIZ_SCENES)}")
    if scene_key == "topics":
        if isinstance(answer, str) and _TOPIC.fullmatch(answer):
            return answer
        raise WrapRuleError("a topics answer is a topic's slug")
    low, high = (0, _MAX_MINUTES) if scene_key == "minutes" else (1, 7)
    if isinstance(answer, int) and not isinstance(answer, bool) and low <= answer <= high:
        return answer
    raise WrapRuleError(f"a {scene_key} answer is a whole number {low} to {high}")


def check_goals(goals: Mapping[str, object]) -> GoalValues:
    """Next year's goals, each a whole number inside `GOAL_LIMITS`; every
    goal out of bounds is named."""
    values: dict[str, int] = {}
    problems = []
    for field in ("mentees", "hours", "sessions"):
        low, high = getattr(GOAL_LIMITS, field)
        value = goals.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and low <= value <= high:
            values[field] = value
        else:
            problems.append(f"{field} must be {low} to {high}")
    if problems:
        raise WrapRuleError("; ".join(problems))
    return GoalValues(**values)
