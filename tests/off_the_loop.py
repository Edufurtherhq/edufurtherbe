"""Every outbound call is made off the event loop (#370), enforced by the suites.

Outbound HTTP here is synchronous, so a call made on the event loop holds the
whole worker for the round trip: every other request waits on Google, Daily,
QStash, Loops or storage. The standard (`project-conventions`) is that async
code reaches an adapter through `asyncio.to_thread`.

A static scan cannot hold that line: it misses a blocking call made through a
sync helper, which is how the session reminders' four QStash calls per booking
went unseen. So the doubles do it instead. Anything a test puts on an adapter
seam of `app.state` is wrapped, and a call that arrives on the event loop thread
fails the test, wherever in the call chain it was made.

**Nor inside a request's open transaction** (decision 402), checked the same way:
a slow vendor would hold the transaction, its locks and its connection for as
long as it takes to answer. `watched` notes the sessions a request opens.
"""

from __future__ import annotations

import asyncio
import functools
import inspect
from contextvars import ContextVar
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

#: The `app.state` names an outbound adapter is read from. One list, so a new
#: seam is guarded by adding its name here.
ADAPTER_SEAMS = frozenset(
    {
        "analytics_reader",
        "audiences",
        "auth_admin",
        "calendar",
        "calendar_account_email",
        "calendar_exchange",
        "free_busy",
        "intake_storage",
        "meeting_rooms",
        "notifier",
        "scheduler",
        "storage",
        "video_host",
        "web_push",
        "writing_assistant",
    }
)


#: Calls made with a row locked on purpose, by method so nothing else of the same
#: adapter is let through: the outbox's sends, whose lock stops a second one, and
#: a marketing choice's, whose lock keeps Emailit's order (`apply_choices`).
LOCKED_ON_PURPOSE = frozenset(
    {
        "audiences.resume_marketing",
        "audiences.stop_marketing",
        "audiences.tag_contact",
        "audiences.untag_contact",
        "notifier.send",
        "web_push.send",
    }
)

#: Methods of an adapter that call nobody: they build a string or sign a token.
LOCAL = frozenset({"storage.path_of", "storage.public_url", "video_host.playback_token"})

#: The sessions this request opened.
_opened: ContextVar[tuple[AsyncSession, ...]] = ContextVar("opened", default=())


def watched(factory: Any) -> Any:
    """`factory`, noting each session it makes, for `refuse_in_a_transaction`."""

    def make(*args: Any, **kwargs: Any) -> AsyncSession:
        session: AsyncSession = factory(*args, **kwargs)
        _opened.set((*_opened.get(), session))
        return session

    return make


class CalledInATransactionError(AssertionError):
    """An outbound adapter was called while its request held a transaction."""


def refuse_in_a_transaction(what: str) -> None:
    """Fail if the request making this call has a transaction open. Read on the
    worker thread, whose context `asyncio.to_thread` copies from the request."""
    if what in LOCAL | LOCKED_ON_PURPOSE:
        return
    if any(session.in_transaction() for session in _opened.get()):
        raise CalledInATransactionError(
            f"{what} was called inside a request's transaction; commit first (decision 402)"
        )


class BlockedTheLoopError(AssertionError):
    """An outbound adapter was called on the event loop thread."""


def refuse_on_the_loop(what: str) -> None:
    """Fail if the caller is on a thread running an event loop."""
    if what in LOCAL:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    raise BlockedTheLoopError(
        f"{what} was called on the event loop; reach it through asyncio.to_thread (#370)"
    )


def guarded(name: str, value: Any) -> Any:
    """`value`, wrapped so calling it, or any method on it, checks the thread."""
    if value is None or isinstance(value, OffTheLoop) or _is_async(value):
        return value
    if inspect.isroutine(value) or isinstance(value, functools.partial):
        return _checked(name, value)
    return OffTheLoop(name, value)


def _is_async(value: Any) -> bool:
    """A coroutine function is called on the loop by definition, and does its
    own thread hop inside when it needs one (the free/busy reader does)."""
    return inspect.iscoroutinefunction(value)


def _checked(name: str, call: Any) -> Any:
    @functools.wraps(call)
    def checked(*args: Any, **kwargs: Any) -> Any:
        refuse_on_the_loop(name)
        refuse_in_a_transaction(name)
        return call(*args, **kwargs)

    return checked


class OffTheLoop:
    """A stand-in's methods, each refusing to run on the event loop.

    Attributes that are not methods pass straight through, so a test reading
    back what its fake recorded (`calendar.conferences`) sees the real list.
    """

    def __init__(self, name: str, target: Any) -> None:
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_target", target)

    def __getattr__(self, attribute: str) -> Any:
        value = getattr(self._target, attribute)
        if callable(value) and not attribute.startswith("_") and not _is_async(value):
            return _checked(f"{self._name}.{attribute}", value)
        return value

    def __setattr__(self, attribute: str, value: Any) -> None:
        setattr(self._target, attribute, value)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        refuse_on_the_loop(self._name)
        refuse_in_a_transaction(self._name)
        return self._target(*args, **kwargs)
