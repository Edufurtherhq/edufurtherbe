"""Rows per statement for an enqueue that takes many at once.

asyncpg refuses a statement with more than 32,767 bind parameters, so a write
that can be handed every member (a backfill, a grant to every mentee) runs one
statement per chunk. One constant and one helper, so every such write stays
under the same ceiling.
"""

from collections.abc import Iterator, Sequence

#: A few parameters a row, well inside asyncpg's 32,767.
STATEMENT_CHUNK = 1000


def chunked[T](items: Sequence[T]) -> Iterator[Sequence[T]]:
    """``items`` in slices of at most `STATEMENT_CHUNK`, in order."""
    for start in range(0, len(items), STATEMENT_CHUNK):
        yield items[start : start + STATEMENT_CHUNK]
