"""Manually recover or dry-run the QStash-owned daily retention sweep.

Deletes intake uploads no booking used, intake files past the configured
retention, message files never sent (decision 302), idempotency keys more
than an hour past expiry (#353), visitor day keys of past days (decision 348),
and the public site's forms past their 90 or 180 days (decision 397).
`--dry-run` counts every step and deletes nothing.
"""

from __future__ import annotations

from app.infra.jobs.cli import run_job_cli


def main() -> int:
    return run_job_cli(
        "sweep-intake-files", description=__doc__, dry_run_help="Roll back every database change."
    )


if __name__ == "__main__":
    raise SystemExit(main())
