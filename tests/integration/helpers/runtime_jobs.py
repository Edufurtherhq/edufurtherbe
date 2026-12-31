"""The runtime jobs, run against a test's own database."""

from __future__ import annotations

from app.infra.jobs.runner import RuntimeJobs
from conftest import settings_on


def jobs_on(database: str) -> RuntimeJobs:
    return RuntimeJobs(settings_on(database))
