"""The daily retention job (`sweep-intake-files`) run against a test database."""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings, get_settings
from app.infra.jobs import runner
from app.infra.storage.supabase import SupabaseStorage


async def run_retention_job(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    *,
    dry_run: bool = False,
    storage: SupabaseStorage | None = None,
    settings: Settings | None = None,
) -> dict[str, int]:
    """One run; without `storage`, every step but the files'."""
    monkeypatch.setattr(runner, "intake_storage_for", lambda _s, _c: storage)
    jobs = runner.RuntimeJobs(settings or get_settings(), engine=engine)
    return await jobs._sweep_intake_files(dry_run=dry_run)
