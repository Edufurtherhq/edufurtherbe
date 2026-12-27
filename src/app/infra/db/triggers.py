"""Holding a trigger off while a writer supplies its own values.

Lived in ``infra/etl/loader.py`` until the provisioning CLI needed it too.
Nothing about it is ETL — it disables a named trigger on an arbitrary table
inside the caller's transaction — and a general database mechanic filed under a
phase-specific module is one the next author does not find. The failure mode of
not finding it is silent: 1,200 migrated ``updated_at`` values overwritten with
the writer's clock, with every row-count and null-rate check still passing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import AsyncExitStack, asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

TRIGGER = "trg_set_updated_at"


@asynccontextmanager
async def timestamps_from_source(connection: AsyncConnection, table: str) -> AsyncIterator[None]:
    """Hold ``trg_set_updated_at`` off for the duration of a write.

    A context manager rather than two calls, so the pair cannot be half-written
    — and exported rather than private, because every later phase's loader needs
    exactly this and copying two SQL statements around is how one of them ends up
    missing its partner.

    **``ENABLE`` runs on the success path only, and that is deliberate.** The
    obvious shape here is ``try/finally``, and it is wrong: ``ALTER TABLE ...
    DISABLE TRIGGER`` is transactional in PostgreSQL, so a failed write rolls the
    disable back along with everything else. A ``finally`` would instead fire
    inside an already-aborted transaction, raise ``InFailedSQLTransactionError``,
    fail to re-enable anything, **and replace the original exception with a
    misleading one** — hiding the constraint violation that actually stopped the
    write. That was written, tested, and caught here rather than in a rehearsal.

    The correctness of this therefore rests on the caller being **inside a
    transaction**. Outside one, each statement autocommits, a mid-write failure
    leaves the trigger disabled, and nothing puts it back.

    ``DISABLE TRIGGER`` takes a SHARE ROW EXCLUSIVE lock (other writes wait, reads
    do not) and requires table ownership. Both are fine for the callers that
    exist: the migration role owns the table, the ETL runs during the cutover
    freeze, and provisioning holds the lock for a single ``UPDATE`` with its
    network call already done.
    """
    if not connection.in_transaction():
        raise RuntimeError(
            "the trigger must be disabled inside a transaction, so a failed write "
            "rolls it back — see this function's docstring"
        )

    await connection.execute(text(f"ALTER TABLE {table} DISABLE TRIGGER {TRIGGER}"))
    yield
    # No `finally`: on failure the rollback restores the trigger, and re-enabling
    # here would raise inside the aborted transaction and mask the real error.
    await connection.execute(text(f"ALTER TABLE {table} ENABLE TRIGGER {TRIGGER}"))


#: How long a write that shares the table with live traffic waits for its lock.
LIVE_LOCK_TIMEOUT = "3s"


@asynccontextmanager
async def timestamps_kept_live(connection: AsyncConnection, table: str) -> AsyncIterator[None]:
    """`timestamps_from_source` for a hand-run backfill on a table in use.

    The hold blocks every other write to ``table`` until the caller commits, so
    this gives up after `LIVE_LOCK_TIMEOUT` rather than queue live traffic
    behind it. Rows read inside it cannot change before they are written.
    """
    await connection.execute(text(f"SET LOCAL lock_timeout = '{LIVE_LOCK_TIMEOUT}'"))
    async with timestamps_from_source(connection, table):
        yield


@asynccontextmanager
async def timestamps_from_source_across(
    connection: AsyncConnection, tables: Sequence[str]
) -> AsyncIterator[None]:
    """The same, for a loader that writes several tables in one transaction.

    A phase that writes seven tables needs the trigger held off on all seven, and
    the shape that gets written otherwise is a loop in the caller — which lives in
    ``scripts/``, where no gate can see it, and which is one ``break`` away from
    covering six. Here it is one call and the count is the argument.

    ``AsyncExitStack`` rather than nesting, because the number of tables is data.
    Every guarantee of the single-table version carries: the disable is
    transactional, a failure rolls it back, and re-enabling happens on the
    success path only so an aborted transaction cannot mask the real error with
    ``InFailedSQLTransactionError``.
    """
    async with AsyncExitStack() as stack:
        for table in tables:
            await stack.enter_async_context(timestamps_from_source(connection, table))
        yield
