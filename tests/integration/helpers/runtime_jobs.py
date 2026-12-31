"""The runtime jobs, run against a test's own database."""

from __future__ import annotations

from pydantic import SecretStr

from app.core.config import Settings
from app.infra.jobs.runner import RuntimeJobs


def jobs_on(database: str) -> RuntimeJobs:
    return RuntimeJobs(Settings(_env_file=None, database_url=SecretStr(database)))
