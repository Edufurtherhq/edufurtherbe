"""An index for the Emailit tag drain's "is there a later row?" check (decision 372).

Revision ID: d3f8a6c2e517
Revises: b4e7a2c91d05
Create Date: 2026-12-05 12:00:00.000000

``ix_outbox_events_tag_contact`` on ``(payload ->> 'recipient_id',
payload ->> 'tag', created_at)``, partial on ``destination = 'emailit_tag'``.
Before applying a tag row, `drain_emailit_tags` asks whether a later row for
the same contact and tag exists, so that the latest row wins. ``outbox_events``
keeps every row it has ever written, emails included, and without this index
that question scans the whole table once per tag row.

**Partial on the tag destination**, so the index holds only the few tag rows
and never the emails. The drain names the destination and both keys as
literals, so a generic plan matches this predicate and these expressions.

Purely additive: an index changes no result, so old and new code agree during
a rolling deploy. Built ``CONCURRENTLY`` with a short ``lock_timeout``, as
``a1c7e46b02d9`` explains: the table is live and written by every request.
The downgrade drops it, also concurrently, and loses nothing.
"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d3f8a6c2e517"
down_revision: str | Sequence[str] | None = "b4e7a2c91d05"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEX = "ix_outbox_events_tag_contact"


def upgrade() -> None:
    # `IF NOT EXISTS` would keep an INVALID index from a failed build, so drop first.
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
        op.execute(
            f"CREATE INDEX CONCURRENTLY {INDEX} ON outbox_events "
            "((payload ->> 'recipient_id'), (payload ->> 'tag'), created_at) "
            "WHERE destination = 'emailit_tag'"
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '3s'")
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX}")
