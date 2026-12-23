"""The helpers that build a route's published `responses`."""

from __future__ import annotations

from typing import Any

from app.api.errors import DECLINED_CONFLICT, with_declined
from app.domain.attendance import CALL_PAGE_REQUESTS_PER_WINDOW, CALL_PAGE_WINDOW_SECONDS

HEADERS = {"Retry-After": {"schema": {"type": "integer"}}}


def test_the_declined_conflict_keeps_what_a_409_already_documents() -> None:
    held: dict[int | str, dict[str, Any]] = {409: {"description": "Full.", "headers": HEADERS}}

    documented = with_declined(held)

    assert documented[409] == {
        "description": f"Full.\n\n{DECLINED_CONFLICT}",
        "headers": HEADERS,
    }
    assert held == {409: {"description": "Full.", "headers": HEADERS}}


def test_the_declined_conflict_stands_alone_where_no_409_was_documented() -> None:
    assert with_declined({}) == {409: {"description": DECLINED_CONFLICT}}


def test_the_call_page_says_its_limit_in_order(openapi_spec: dict[str, Any]) -> None:
    said = [
        operation["responses"]["429"]["description"]
        for path, methods in openapi_spec["paths"].items()
        if "/call" in path
        for operation in methods.values()
        if "429" in operation.get("responses", {})
    ]
    for what in ("tokens", "reports"):
        limit = f"{CALL_PAGE_REQUESTS_PER_WINDOW} {what} in {CALL_PAGE_WINDOW_SECONDS:g} seconds"
        assert any(limit in description for description in said), what
