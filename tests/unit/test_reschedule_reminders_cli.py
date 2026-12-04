"""`--apply` refuses unless QStash and the public address are configured:
with the null scheduler every publish would "succeed" and nothing would be
queued, and the run would report success."""

from __future__ import annotations

from typing import Any

import pytest
from scripts import reschedule_session_reminders as cli

from app.infra.clients.scheduler import NullScheduler


class Settings:
    public_base_url = "https://api.example.test"


def no_database(**_: Any) -> None:
    raise AssertionError("the database was reached")


@pytest.mark.parametrize(
    ("scheduler", "base_url"),
    [(NullScheduler(), "https://api.example.test"), (object(), None)],
    ids=["no-qstash", "no-public-url"],
)
def test_apply_with_a_gap_refuses_before_touching_the_database(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scheduler: object,
    base_url: str | None,
) -> None:
    settings = Settings()
    settings.public_base_url = base_url  # type: ignore[assignment]
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "scheduler_for", lambda _: scheduler)
    monkeypatch.setattr(cli, "create_database_engine", no_database)
    monkeypatch.setattr("sys.argv", ["reschedule_session_reminders.py", "--apply"])

    assert cli.main() == 1
    assert "refusing: not configured" in capsys.readouterr().out
