"""Manually recover or dry-run the QStash-owned credit reminder job."""

from __future__ import annotations

from app.infra.jobs.cli import run_job_cli


def main() -> int:
    return run_job_cli(
        "credit-reminders", description=__doc__, dry_run_help="Report without writing."
    )


if __name__ == "__main__":
    raise SystemExit(main())
