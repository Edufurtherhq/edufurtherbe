"""Stand-ins for the database engine that jobs and scripts open
(`infra.db.engine.database_engine`).

One home, so every test patches the same seam with the same double
(settled decision #43).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

#: The one factory `database_engine` builds every engine through.
ENGINE_FACTORY = "app.infra.db.engine.create_database_engine"


class FakeEngine:
    """Stands for an engine nothing queries; records that it was disposed."""

    def __init__(self) -> None:
        self.disposed = False

    async def dispose(self) -> None:
        self.disposed = True


class BorrowedEngine:
    """The test's real engine, lent to the code under test, which must not dispose it."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    def __getattr__(self, name: str) -> Any:
        return getattr(self._engine, name)

    async def dispose(self) -> None:
        return None


def no_database(*_args: Any, **_kwargs: Any) -> None:
    """Patched over the factory: a refused run must not reach it."""
    raise AssertionError("the database was reached")


def patch_engine(
    monkeypatch: pytest.MonkeyPatch,
    engine: object = None,
    *,
    factory: Callable[..., object] | None = None,
) -> None:
    """Make every engine a job or script opens ``engine``, or whatever ``factory`` builds."""
    monkeypatch.setattr(ENGINE_FACTORY, factory or (lambda *_args, **_kwargs: engine))
