"""The guards the suites enforce #370 and decision 402 with: they must refuse,
and only refuse, a call made on the event loop or inside the request's own
transaction. A guard that never fires passes every suite."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest
from tests.off_the_loop import (
    BlockedTheLoopError,
    CalledInATransactionError,
    guarded,
    watched,
)


@dataclass
class Adapter:
    calls: list[str] = field(default_factory=list)

    def send(self) -> str:
        self.calls.append("send")
        return "sent"

    async def busy(self) -> str:
        return "busy"


@pytest.mark.asyncio
async def test_a_method_called_on_the_loop_is_refused() -> None:
    adapter = guarded("notifier", Adapter())

    with pytest.raises(BlockedTheLoopError, match=r"notifier\.send"):
        adapter.send()


@pytest.mark.asyncio
async def test_a_method_called_from_a_thread_runs() -> None:
    adapter = Adapter()

    answer = await asyncio.to_thread(guarded("notifier", adapter).send)

    assert answer == "sent"
    assert adapter.calls == ["send"]


@pytest.mark.asyncio
async def test_a_bare_function_is_guarded_too() -> None:
    def exchange(**_: Any) -> str:
        return "tokens"

    with pytest.raises(BlockedTheLoopError):
        guarded("calendar_exchange", exchange)(code="c")
    assert await asyncio.to_thread(guarded("calendar_exchange", exchange), code="c") == "tokens"


@pytest.mark.asyncio
async def test_an_async_method_is_left_alone() -> None:
    """Awaiting one is on the loop by definition; it does its own thread hop."""
    assert await guarded("free_busy", Adapter()).busy() == "busy"


@pytest.mark.asyncio
async def test_what_a_fake_recorded_reads_through() -> None:
    adapter = Adapter()
    await asyncio.to_thread(guarded("notifier", adapter).send)

    assert guarded("notifier", adapter).calls == ["send"]


def test_outside_any_loop_nothing_is_refused() -> None:
    """Scripts and jobs run sync code with no loop; that is not blocking one."""
    assert guarded("notifier", Adapter()).send() == "sent"


@dataclass
class RequestSession:
    """Only what the guard reads of a session."""

    open: bool = False

    def in_transaction(self) -> bool:
        return self.open


@pytest.mark.asyncio
async def test_a_call_inside_the_requests_transaction_is_refused_until_it_ends() -> None:
    first, second = RequestSession(), RequestSession()
    sessions = iter([first, second])
    make = watched(lambda: next(sessions))
    make()
    first.open = True
    make()
    ask = guarded("calendar", Adapter()).send

    with pytest.raises(CalledInATransactionError, match=r"calendar\.send"):
        await asyncio.to_thread(ask)
    first.open = False
    assert await asyncio.to_thread(ask) == "sent"
    second.open = True
    with pytest.raises(CalledInATransactionError):
        await asyncio.to_thread(ask)


@pytest.mark.asyncio
async def test_another_requests_transaction_is_not_this_ones() -> None:
    async def another_request() -> None:
        watched(lambda: RequestSession(open=True))()

    await asyncio.create_task(another_request())

    assert await asyncio.to_thread(guarded("calendar", Adapter()).send) == "sent"


@pytest.mark.asyncio
async def test_only_the_named_methods_may_be_called_inside_one() -> None:
    watched(lambda: RequestSession(open=True))()

    assert await asyncio.to_thread(guarded("notifier", Adapter()).send) == "sent"
    with pytest.raises(CalledInATransactionError):
        await asyncio.to_thread(guarded("audiences", Adapter()).send)
