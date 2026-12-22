"""The one map from a session's party to its ``sessions`` column (decision 394)."""

from __future__ import annotations

import pytest

from app.domain.enums import SessionParty, SessionRole
from app.infra.db.models.sessions import Session
from app.infra.db.session_stats import party_column


def test_each_party_reads_its_own_column() -> None:
    assert party_column(SessionParty.MENTOR) is Session.mentor_id
    assert party_column(SessionParty.MENTEE) is Session.mentee_id


def test_a_value_that_is_not_a_party_fails_rather_than_reading_the_mentee() -> None:
    with pytest.raises(KeyError):
        party_column(SessionRole.OBSERVER)  # type: ignore[arg-type]
