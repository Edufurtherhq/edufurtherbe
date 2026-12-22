"""The one entry point every manual job script runs through.

Each ``scripts/<job>.py`` recovers or dry-runs one QStash-owned job by hand.
They differ only in the job and the words; the parsing, the console set-up and
the run are written here once (non-negotiable 8).
"""

from __future__ import annotations

import argparse
import asyncio

from app.core.config import get_settings
from app.infra.etl.cli import EXIT_OK, configure_streams
from app.infra.jobs.runner import RuntimeJobs

__all__ = ["run_job_cli"]


async def _run(job: str, *, dry_run: bool) -> int:
    result = await RuntimeJobs(get_settings()).run(job, dry_run=dry_run)
    print(f"{result.status}: {result.counts}")
    return EXIT_OK


def run_job_cli(job: str, *, description: str | None, dry_run_help: str) -> int:
    """Parse ``--dry-run``, make the console safe, and run `job` once."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--dry-run", action="store_true", help=dry_run_help)
    configure_streams()
    return asyncio.run(_run(job, dry_run=parser.parse_args().dry_run))
