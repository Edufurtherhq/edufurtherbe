"""The entry points every manual script runs through.

Each ``scripts/<job>.py`` recovers or dry-runs one QStash-owned job by hand
(`run_job_cli`), and each one-off ``--apply`` script dry-runs by default and
writes only when told (`run_apply_cli`). They differ only in the work and the
words; the parsing, the console set-up, the run and the engine's lifetime are
written here once (non-negotiable 8).
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.config import get_settings
from app.infra.db.engine import database_engine
from app.infra.etl.cli import EXIT_OK, configure_streams
from app.infra.jobs.runner import RuntimeJobs

__all__ = [
    "EngineWork",
    "apply_parser",
    "parse_cli",
    "run_apply_cli",
    "run_backfill",
    "run_job_cli",
    "with_apply",
]


class EngineWork(Protocol):
    """A script's work once the database is open: an exit code out."""

    def __call__(self, *, engine: AsyncEngine) -> Awaitable[int]: ...


class ApplyWork(Protocol):
    """The same, for a script whose only choice is ``--apply``."""

    def __call__(self, *, apply: bool, engine: AsyncEngine) -> Awaitable[int]: ...


class Backfill[T](Protocol):
    """One pass over the data: counts without ``apply``, writes with it, and
    leaves the commit to its caller."""

    def __call__(self, session: AsyncSession, /, *, apply: bool) -> Awaitable[T]: ...


def _flag_parser(
    description: str | None, flag: str, help_text: str | None
) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(flag, action="store_true", help=help_text)
    return parser


def parse_cli(parser: argparse.ArgumentParser) -> argparse.Namespace:
    """Make the console safe, then parse: a help text or a refusal prints safely too."""
    configure_streams()
    return parser.parse_args()


async def _run(job: str, *, dry_run: bool) -> int:
    result = await RuntimeJobs(get_settings()).run(job, dry_run=dry_run)
    print(f"{result.status}: {result.counts}")
    return EXIT_OK


def run_job_cli(job: str, *, description: str | None, dry_run_help: str) -> int:
    """Parse ``--dry-run``, make the console safe, and run `job` once."""
    args = parse_cli(_flag_parser(description, "--dry-run", dry_run_help))
    return asyncio.run(_run(job, dry_run=args.dry_run))


def apply_parser(description: str | None, *, apply_help: str | None) -> argparse.ArgumentParser:
    """A parser whose one shared flag is ``--apply``; a script adds its own after it."""
    return _flag_parser(description, "--apply", apply_help)


async def _on_engine(work: EngineWork) -> int:
    async with database_engine(get_settings()) as engine:
        return await work(engine=engine)


def with_apply(run: ApplyWork) -> Callable[[argparse.Namespace], EngineWork]:
    """The `start` of a script whose only argument is ``--apply``."""
    return lambda args: partial(run, apply=args.apply)


async def run_backfill[T](
    backfill: Backfill[T], report: Callable[[T], int], *, apply: bool, engine: AsyncEngine
) -> int:
    """One backfill in one transaction: committed on ``apply``, else rolled back.

    `report` prints what it found and returns the exit code.
    """
    async with AsyncSession(engine) as session:
        result = await backfill(session, apply=apply)
        if apply:
            await session.commit()
        else:
            await session.rollback()
    code = report(result)
    print("written" if apply else "dry run: nothing written")
    return code


def run_apply_cli(
    start: Callable[[argparse.Namespace], EngineWork | int], parser: argparse.ArgumentParser
) -> int:
    """Parse, make the console safe, and run a dry-run-by-default script.

    `start` reads the parsed arguments (``args.apply`` among them) and returns
    either an exit code, when it refused or finished on its own, or the work to
    run on an engine this opens and disposes. A refusal therefore never opens
    the database.
    """
    step = start(parse_cli(parser))
    if isinstance(step, int):
        return step
    return asyncio.run(_on_engine(step))
