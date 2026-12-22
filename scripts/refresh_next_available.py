"""Manually recover or dry-run the QStash-owned next-available refresh job."""

from __future__ import annotations

from app.infra.jobs.cli import run_job_cli


def main() -> int:
    return run_job_cli(
        "refresh-next-available",
        description=__doc__,
        dry_run_help="Roll back every database change.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
