"""What `test_first_sign_in.py` shares with other test modules."""

from __future__ import annotations

from uuid import UUID

from conftest import api_token, bearer

URL = "/api/v1/me"


def token_for(auth_id: UUID, email: str | None) -> dict[str, str]:
    return bearer(api_token(auth_id, email=email))
