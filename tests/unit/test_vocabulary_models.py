"""A response model that holds one field per member of a vocabulary keeps
every member (decision 394's audit).

Each is filled with `**row`, and pydantic drops a key the model does not
declare, so a member added to the vocabulary and not to the model would vanish
from the response with every gate green. The models stay declared and typed;
these fail the moment a model and its vocabulary differ, in members or order.
"""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from pydantic import BaseModel

from app.api.schemas.admin_analytics import MissedRead, OutcomesRead
from app.api.schemas.admin_mentors import AdminTabCountsRead
from app.api.schemas.admin_sessions import AdminSessionCountsRead, AdminSessionsSummaryRead
from app.domain.admin_mentors import AdminMentorTab
from app.domain.analytics import OUTCOMES
from app.domain.analytics_delivery import MISSED_KEYS
from app.domain.enums import SessionStatus

#: Each model, and the field names its vocabulary gives it, in order.
MODELS: list[tuple[type[BaseModel], Iterable[str]]] = [
    (AdminSessionCountsRead, SessionStatus),
    (AdminTabCountsRead, AdminMentorTab),
    (OutcomesRead, ("requests", *OUTCOMES)),
    (MissedRead, MISSED_KEYS),
]


@pytest.mark.parametrize(
    ("model", "vocabulary"), [pytest.param(*pair, id=pair[0].__name__) for pair in MODELS]
)
def test_a_models_fields_are_its_vocabulary_in_order(
    model: type[BaseModel], vocabulary: Iterable[str]
) -> None:
    assert list(model.model_fields) == [str(member) for member in vocabulary]


def test_every_missed_reason_is_described() -> None:
    undescribed = [name for name, f in MissedRead.model_fields.items() if not f.description]

    assert undescribed == []


def test_the_sessions_summary_sends_every_status_count() -> None:
    row = {str(status): n for n, status in enumerate(SessionStatus, start=1)}
    row |= {"total": 36, "respond_soon": 1, "starting_soon": 2}

    counts = AdminSessionsSummaryRead.of(row).model_dump()["counts"]

    assert counts == {str(status): row[str(status)] for status in SessionStatus}
