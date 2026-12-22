"""Every recovery CLI and HTTP endpoint share the RuntimeJobs entrypoint."""

from __future__ import annotations

import argparse
import sys
from importlib import import_module
from typing import Any

import pytest

from app.infra.jobs import cli
from app.infra.jobs.runner import JobResult

#: The job scripts that run through `infra.jobs.cli.run_job_cli` (decision 394).
JOB_SCRIPTS = [
    ("scripts.settle_sessions", "settle-sessions"),
    ("scripts.remind_expiring_credits", "credit-reminders"),
    ("scripts.grant_monthly_credits", "monthly-credits"),
    ("scripts.expire_credits", "expire-credits"),
    ("scripts.refresh_next_available", "refresh-next-available"),
    ("scripts.sweep_intake_files", "sweep-intake-files"),
    ("scripts.purge_deleted_users", "purge-deleted-users"),
]


def a_fake_runner(calls: list[tuple[str, bool]]) -> type:
    class FakeJobs:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def run(self, name: str, *, dry_run: bool = False, **_kwargs: Any) -> JobResult:
            calls.append((name, dry_run))
            return JobResult(name=name, job_id=None, status="no-op")

    return FakeJobs


@pytest.mark.parametrize(("module_name", "job_name"), JOB_SCRIPTS)
def test_each_job_script_runs_its_job_through_the_shared_cli(
    monkeypatch: pytest.MonkeyPatch, module_name: str, job_name: str
) -> None:
    module = import_module(module_name)
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(cli, "RuntimeJobs", a_fake_runner(calls))
    monkeypatch.setattr(cli, "configure_streams", lambda: None)
    monkeypatch.setattr(sys, "argv", [module_name, "--dry-run"])

    assert module.main() == 0
    assert calls == [(job_name, True)]


def test_without_the_flag_a_job_script_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, bool]] = []
    monkeypatch.setattr(cli, "RuntimeJobs", a_fake_runner(calls))
    monkeypatch.setattr(cli, "configure_streams", lambda: None)
    monkeypatch.setattr(sys, "argv", ["settle_sessions"])

    assert import_module("scripts.settle_sessions").main() == 0
    assert calls == [("settle-sessions", False)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("module_name", "job_name"),
    [
        ("scripts.sync_institutions", "sync-institutions"),
    ],
)
async def test_each_cli_calls_the_shared_runner(
    monkeypatch: pytest.MonkeyPatch, module_name: str, job_name: str
) -> None:
    module = import_module(module_name)
    calls: list[tuple[str, bool]] = []

    class FakeJobs:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def run(self, name: str, *, dry_run: bool = False, **_kwargs: Any) -> JobResult:
            calls.append((name, dry_run))
            return JobResult(name=name, job_id=None, status="no-op")

    monkeypatch.setattr(module, "RuntimeJobs", FakeJobs)
    args = argparse.Namespace(dry_run=True, from_file=None)

    assert await module.run(args) == 0
    assert calls == [(job_name, True)]
