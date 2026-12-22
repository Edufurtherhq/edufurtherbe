"""Manually recover or dry-run the QStash-owned session settlement job."""

from __future__ import annotations

from app.infra.jobs.cli import run_job_cli


def main() -> int:
    return run_job_cli(
        "settle-sessions", description=__doc__, dry_run_help="Roll back every database change."
    )


if __name__ == "__main__":
    raise SystemExit(main())
