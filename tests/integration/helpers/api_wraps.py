"""What `test_api_wraps.py` shares with other test modules."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.test_wrap_edition_script import (  # noqa: F401 - letter_fixture is a fixture
    APP,
    NOW,
    call,
    content_file,
    held_in_march,
    letter_fixture,
    load,
)

from app.infra.etl.cli import EXIT_OK


async def move(engine: AsyncEngine, key: str, *statuses: str) -> None:
    for status in statuses:
        assert await call(engine, "status", "--edition", key, "--to", status) == EXIT_OK


async def switch(engine: AsyncEngine, key: str, *switches: str) -> None:
    assert await call(engine, "set-flag", "--edition", key, *switches) == EXIT_OK
