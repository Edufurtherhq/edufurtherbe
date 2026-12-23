"""What `test_api_me_intake.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID


def url(session_type: UUID) -> str:
    return f"/api/v1/me/session-types/{session_type}/questions"
