"""The Emailit member sync's two jobs (decision 377): the hourly
`sync-emailit-members` drain, on its own budget, and the nightly
`reconcile-emailit-members`, a no-op when nothing drifted."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.infra.jobs import runner
from app.infra.jobs.runner import RuntimeJobs

pytestmark = pytest.mark.asyncio

ON = Settings(
    _env_file=None,
    emailit_member_sync_enabled=True,
    emailit_api_key=SecretStr("secret_test-emailit-key"),
    emailit_member_audience_complete_id="aud_done",
    emailit_member_audience_incomplete_id="aud_todo",
)


class Reconciled(RuntimeJobs):
    def __init__(self, counts: dict[str, int]) -> None:
        super().__init__(ON)
        self.counts = counts

    async def _reconcile_emailit_members(self, *, dry_run: bool) -> dict[str, int]:
        del dry_run
        return self.counts


async def test_a_reconcile_that_found_no_drift_is_a_no_op() -> None:
    result = await Reconciled({"members": 40, "drifted": 0, "unknown": 3}).run(
        "reconcile-emailit-members"
    )

    assert result.status == "no-op"


async def test_a_reconcile_that_queued_someone_did_work() -> None:
    result = await Reconciled({"members": 40, "drifted": 1, "unknown": 0}).run(
        "reconcile-emailit-members"
    )

    assert result.status == "completed"


class Engine:
    async def dispose(self) -> None:
        return None


class Session:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> Session:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.fixture
def drained(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    seen: dict[str, Any] = {"session": Session()}

    async def fake_drain(_session: Any, **kwargs: Any) -> dict[str, int]:
        seen["kwargs"] = kwargs
        return {"synced": 2, "removed": 1, "skipped": 0, "opted_out": 0, "failed": 1}

    monkeypatch.setattr(runner, "create_database_engine", lambda _s: Engine())
    monkeypatch.setattr(runner, "create_session_factory", lambda _e: lambda: seen["session"])
    monkeypatch.setattr(runner, "drain_member_sync", fake_drain)
    return seen


async def test_the_member_drain_is_its_own_job_with_its_own_deadline(
    drained: dict[str, Any],
) -> None:
    result = await RuntimeJobs(ON).run("sync-emailit-members")

    assert result.status == "completed"
    assert result.counts == {"members_synced": 3, "members_failed": 1}
    assert drained["kwargs"]["deadline"] is not None
    assert drained["kwargs"]["targets"].complete == "aud_done"
    assert drained["session"].commits == 1


async def test_the_member_drain_sends_nothing_while_off(drained: dict[str, Any]) -> None:
    result = await RuntimeJobs(Settings(_env_file=None)).run("sync-emailit-members")

    assert result.status == "no-op"
    assert "kwargs" not in drained


async def test_a_dry_run_member_drain_sends_nothing(drained: dict[str, Any]) -> None:
    result = await RuntimeJobs(ON).run("sync-emailit-members", dry_run=True)

    assert result.status == "no-op"
    assert "kwargs" not in drained
