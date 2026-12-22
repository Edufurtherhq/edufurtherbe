"""The advisory locks: one statement, one table of namespaces."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from app.infra.db.locks import LockNamespace, xact_lock

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: Each namespace as it was before the enum: four ASCII bytes, unchanged, so a
#: release that runs beside the last one takes the same locks.
BEFORE = {
    "CREDIT": 0x43524544,
    "SLOT": 0x534C4F54,
    "IMAGE": 0x494D4147,
    "INVITE_CODE": 0x494E5654,
    "MENTEE_LIMIT": 0x4D4C494D,
    "MESSAGE_EMAIL": 0x4D41494C,
    "SESSION_TYPE_LIMIT": 0x53545950,
    "LINK": 0x4C494E4B,
    "WRITING_ASSIST": 0x57415354,
}


def test_every_namespace_keeps_its_value() -> None:
    assert {member.name: member.value for member in LockNamespace} == BEFORE


def test_no_two_namespaces_share_a_value() -> None:
    """`@unique` makes an alias an import-time error; this pins that it is there."""
    values = [member.value for member in LockNamespace]
    assert len(values) == len(set(values))


def test_each_namespace_fits_postgres_int4() -> None:
    """`pg_advisory_xact_lock(int4, int4)`: a wider value is a runtime error."""
    assert all(0 < member.value < 2**31 for member in LockNamespace)


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def execute(self, statement: Any, params: dict[str, Any]) -> None:
        self.calls.append((str(statement), params))


@pytest.mark.asyncio
async def test_xact_lock_takes_the_transaction_lock_on_the_hashed_key() -> None:
    session = _Recorder()
    key = str(uuid4())

    await xact_lock(session, LockNamespace.CREDIT, key)  # type: ignore[arg-type]

    assert session.calls == [
        ("SELECT pg_advisory_xact_lock(:ns, hashtext(:key))", {"ns": 0x43524544, "key": key})
    ]


#: The single-key (`bigint`) locks, whose keyspace is apart from the namespaced one.
SINGLE_KEY = {"featured_store.py", "outbox.py"}


@pytest.mark.parametrize("spelling", ["pg_advisory_xact_lock(", "_LOCK_NAMESPACE ="])
def test_the_lock_is_written_only_in_locks(spelling: str) -> None:
    source = PROJECT_ROOT / "src" / "app"
    copies = [
        path.relative_to(PROJECT_ROOT).as_posix()
        for path in source.rglob("*.py")
        if path.name not in {"locks.py", *SINGLE_KEY} and spelling in path.read_text("utf-8")
    ]
    assert copies == []
