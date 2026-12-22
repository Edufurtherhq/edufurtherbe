"""Manually recover or dry-run the QStash-owned daily account purge.

Purges accounts deleted with `DELETE /me` once their 30 days pass: their own
data goes, the account row is anonymised, sessions and reviews stay unnamed.
`--dry-run` counts the accounts due and changes nothing.
"""

from __future__ import annotations

from app.infra.jobs.cli import run_job_cli


def main() -> int:
    return run_job_cli(
        "purge-deleted-users", description=__doc__, dry_run_help="Count only; change nothing."
    )


if __name__ == "__main__":
    raise SystemExit(main())
