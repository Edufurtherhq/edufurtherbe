"""Transaction-scoped advisory locks: one statement, one table of namespaces.

`pg_advisory_xact_lock(int4, int4)` has **one global keyspace**, so every
caller names its own first key, a `LockNamespace`, and hashes its subject into
the second with `hashtext` (stable across sessions, and int4-wide where
`hashtextextended` is bigint). Serialising callers on the same subject is the
point of a lock; the risk is different subsystems hashing the same uuid into
the shared keyspace, which would make a credit spend wait on a slot hold, or
let one believe it held a lock the other took. Hence one namespace each. A hash
collision across *different* subjects in one namespace is possible and
harmless: one caller briefly waits for an unrelated one, never a lost update.

The lock is held until the transaction ends. The single-key locks
(`featured_store.PICK_LOCK`, the PostHog sync, the outbox drain) take the
one-`bigint` form, whose keyspace PostgreSQL keeps apart from this one.
"""

from __future__ import annotations

from enum import IntEnum, unique

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["LockNamespace", "xact_lock"]


@unique
class LockNamespace(IntEnum):
    """Each lock's first key: four ASCII bytes read as an int4. `@unique` makes
    a reused value an import-time error. A value is changeable only between
    releases that never run side by side: nothing persists keyed on it."""

    #: `'CRED'`: one member's credit spend (`credit_writer`).
    CREDIT = 0x43524544
    #: `'SLOT'`: one mentor's slots, held by booking and suggesting (`holds`).
    SLOT = 0x534C4F54
    #: `'IMAG'`: one user's image of one kind (`asset_store`).
    IMAGE = 0x494D4147
    #: `'INVT'`: one invite code (`invite_links`).
    INVITE_CODE = 0x494E5654
    #: `'MLIM'`: one mentee's booking limits (`mentee_limits`).
    MENTEE_LIMIT = 0x4D4C494D
    #: `'MAIL'`: one recipient's message emails (`message_emails`).
    MESSAGE_EMAIL = 0x4D41494C
    #: `'STYP'`: one mentor's session-type creates and limit (`session_type_limit`).
    SESSION_TYPE_LIMIT = 0x53545950
    #: `'LINK'`: one user's profile links (`user_links`).
    LINK = 0x4C494E4B
    #: `'WAST'`: one user's daily writing-assist count for a field.
    WRITING_ASSIST = 0x57415354


_LOCK = text("SELECT pg_advisory_xact_lock(:ns, hashtext(:key))")


async def xact_lock(session: AsyncSession, namespace: LockNamespace, key: str) -> None:
    """Take ``namespace``'s lock on ``key``, held until the transaction ends."""
    await session.execute(_LOCK, {"ns": int(namespace), "key": key})
