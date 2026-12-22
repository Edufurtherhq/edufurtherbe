"""The join window, and what a session becomes once it closes.

**Two windows govern a session and this is the second one.** The *response*
window decides when an unanswered request dies and runs backwards from the start
to ``starts_at - W``; this one decides whether a party was **present**, and it
straddles the start. An earlier draft of the build plan had one value doing both
jobs, and they are not each other's fallback: one applies to
confirmation-required offerings only, the other to every session once confirmed.

``starts_at - lead`` to ``starts_at + 15 minutes``, where the lead is the
``JOIN_WINDOW_OPENS_MINUTES`` setting (owner, 2026-10-08: ten; it was a fixed
five). Asymmetric, and both halves are the human behaviour rather than a round
number: a few minutes early is somebody arriving, and fifteen late is somebody
who was held up rather than somebody who never came. The two ends are separate
because they answer different questions: the opening is configurable, and the
close is when the outcome becomes decidable.

**Every outcome records how it was reached**, in ``session_events.metadata``.
Today that is always ``AttendanceEvidence.REPORTED``, and saying so in the log
is what stops ``completed`` quietly meaning two different things either side of
the first provider integration.

**A recorded arrival is an intention to attend, not an attendance.** Pressing
Join says *I am here now*; it does not say the other party was, or that either
stayed. Two parties can both be recorded present without the session having
happened — one arriving as the other gives up and leaves — and nothing in this
module can see that, because a single instant per party carries no overlap. What
would see it is a repeated signal while a tab is open, from which co-presence
falls out; that is a decision this project has not taken yet, and until it does
``COMPLETED`` means *both parties turned up within the window* rather than *the
session happened*.

**Attendance is client-reported, and there is no second source.** ADR 0004 makes
the calendar a write target and an on-demand free/busy read, so nothing tells
this service that a Meet room had two people in it — and `mentor_stats` already
records that Google Meet's conference records need domain-wide delegation on the
*organiser's* Workspace, which a platform never holds for individual mentors.
The party pressing Join is the signal available, and saying so is what stops a
reader treating `attended` as observed fact.
"""

from __future__ import annotations

import datetime as dt
from enum import StrEnum

from app.core.config import Settings
from app.domain.enums import (
    CallOutcome,
    CallProblem,
    MeetingProvider,
    SessionParty,
    SessionStatus,
)
from app.domain.sessions import CANCELLATION_CUTOFF

__all__ = [
    "CALL_GRACE_CEILING",
    "CALL_PAGE_KEYS",
    "CALL_PAGE_REQUESTS_PER_WINDOW",
    "CALL_PAGE_WINDOW_SECONDS",
    "COUNTED_CALL_PROBLEMS",
    "DOOR_STATUSES",
    "ENTRY_TROUBLE_AFTER",
    "ENTRY_TROUBLE_PRESSES",
    "IN_ROOM_CALL_PROBLEMS",
    "JOIN_CLOSES",
    "JOIN_LEAD_CEILING",
    "PRESENCE_RECORDS_LAG",
    "PRESENCE_RECORDS_PATIENCE",
    "PRESENCE_REPORTING",
    "AttendanceEvidence",
    "absent_party",
    "call_grace",
    "counted_problem",
    "door_window",
    "entry_trouble_applies",
    "has_entry_trouble",
    "join_closes_at",
    "join_opens",
    "join_window",
    "outcome",
    "presence_decides",
    "records_written",
    "session_ends_at",
    "waits_for_records",
    "window_has_closed",
    "within_door_window",
    "within_join_window",
]


class AttendanceEvidence(StrEnum):
    """How an attendance outcome was arrived at, recorded with the outcome.

    **Not in ``domain/enums.py``, deliberately.** That module holds the closed
    vocabularies the *database* constrains — every one of them backs a column
    with a ``CHECK``. This one is a value inside ``session_events.metadata``, a
    JSONB field with no constraint, so putting it there would imply a column
    that does not exist and invite somebody to add one.

    **Written before anything reads it**, which is the opposite of this
    project's usual rule and is justified by exactly one thing: it cannot be
    reconstructed. A session settled today cannot later be re-examined for
    whether anybody observed it, so the fact has to be recorded at the moment
    the outcome is decided or it is lost. `respond_by` staying on an answered
    row is the same argument.

    What it buys: a payout rule can one day require ``OBSERVED`` without a
    second status and without re-judging history, and ``completed`` cannot
    quietly come to mean two different things either side of the first provider
    integration.
    """

    #: Both parties pressed Join. Nothing watched the room, so this says they
    #: each *said* they were there — not that they were there together. Every
    #: outcome carries this today.
    REPORTED = "reported"

    #: The provider saw each party in the room (#382): Daily's
    #: `participant.joined`, or its meeting records at settlement. Written for
    #: every session :func:`presence_decides`; the Join press is then the way
    #: in, not the evidence.
    OBSERVED = "observed"

    #: Decided by presence, but the provider's records could not be read for a
    #: day and the session settled on what the webhook had reported (#393).
    #: Distinct from `OBSERVED` so a payout rule can tell a verified empty room
    #: from the day's patience running out.
    UNVERIFIED = "unverified"


#: The furthest ahead the window may open, which is the cancellation cutoff
#: (Codex on #391). Earlier, and one party could be marked present and enter
#: while the other could still cancel and release the session. The setting's
#: bound in `core/config.py` repeats this as a literal, because config may not
#: import the domain, and a test pins the two together.
JOIN_LEAD_CEILING = CANCELLATION_CUTOFF

#: The longest a room stays open after a session's scheduled end, so a party
#: whose connection drops during an overrun can get back in (owner,
#: 2026-11-22). A room is made with this ceiling and each token carries the
#: configured `call_grace`, so a changed setting applies to every room at once,
#: the same shape as `JOIN_LEAD_CEILING`. `core/config.py` repeats it as a
#: literal bound; a test pins the two.
CALL_GRACE_CEILING = dt.timedelta(minutes=60)


def join_opens(settings: Settings) -> dt.timedelta:
    """How long before the start a party may press Join: the one reader of
    `join_window_opens_minutes` (owner, 2026-10-08: ten, configurable).

    **There is no constant to fall back on**, deliberately. Every window function
    takes this as `opens_before`, so a caller that forgets it fails to type-check
    rather than quietly using a stale lead. The room and its tokens open at the
    same instant, because they are built from the same window.
    """
    return dt.timedelta(minutes=settings.join_window_opens_minutes)


def call_grace(settings: Settings) -> dt.timedelta:
    """How long after the scheduled end a party may still get back into the
    call: the one reader of `call_grace_after_end_minutes` (0, the end itself,
    unless set; 45 in production, owner 2026-11-22). Nobody is ever removed
    from a call; this only decides who may (re)enter."""
    return dt.timedelta(minutes=settings.call_grace_after_end_minutes)


#: How late. **Also when the session's outcome becomes decidable**, which is the
#: same instant deliberately: an outcome settled before the window shut would
#: brand somebody absent while they still had time to arrive.
JOIN_CLOSES = dt.timedelta(minutes=15)


def session_ends_at(starts_at: dt.datetime, duration_minutes: int) -> dt.datetime:
    """When a session is over: the room closes, the door shuts, and no arrival
    is recorded after it. One definition, because three places needed it."""
    return starts_at + dt.timedelta(minutes=duration_minutes)


def join_closes_at(starts_at: dt.datetime, duration_minutes: int) -> dt.datetime:
    """When arrivals stop: fifteen minutes in, or the session's end if sooner.
    Separate from the opening, which is configured, so settlement needs no setting."""
    return min(starts_at + JOIN_CLOSES, session_ends_at(starts_at, duration_minutes))


def join_window(
    starts_at: dt.datetime, duration_minutes: int, *, opens_before: dt.timedelta
) -> tuple[dt.datetime, dt.datetime]:
    """The half-open interval a party may mark themselves present in.

    **Closes fifteen minutes in, or when the session ends if that is sooner**
    (owner's decision, 2026-10-08). A session may be as short as five minutes,
    and a fixed fifteen let a party arrive at a session already over: marked
    present for it, and handed a token for a room that had closed.

    Returned as a pair rather than as two calls so the two ends cannot be
    derived from different constants by two callers — the shape the response
    window's own history warns about.
    """
    return starts_at - opens_before, join_closes_at(starts_at, duration_minutes)


#: Which sessions may be entered at all: agreed to, and not called off.
#:
#: **Not only `confirmed`**, and that was a bug a review caught. Settlement moves
#: a session to `completed` or `no_show` the moment its join window shuts —
#: fifteen minutes in — while the session is still running and its room still
#: open. A door that required `confirmed` therefore stopped working at whichever
#: point in the hour the settlement job happened to run, which is the opposite of
#: what it was built for. The outcome is settled; the room is not closed.
#:
#: Excludes everything that never happened by agreement: a pending request, a
#: declined or withdrawn one, an expired one, and a cancellation.
DOOR_STATUSES = frozenset({SessionStatus.CONFIRMED, SessionStatus.COMPLETED, SessionStatus.NO_SHOW})


def door_window(
    starts_at: dt.datetime,
    duration_minutes: int,
    *,
    opens_before: dt.timedelta,
    closes_after: dt.timedelta,
) -> tuple[dt.datetime, dt.datetime]:
    """When a party may be handed a way into the room: from the join window
    opening until the session's end plus ``closes_after`` (#379; the grace is
    `call_grace`, owner 2026-11-22).

    **Not the join window, and the difference is the point.** That window
    closes fifteen minutes in (or at a shorter session's end) because it is also
    when the outcome becomes decidable — an arrival recorded later would change a verdict
    already reached. Getting *in* has no such constraint, and the room and its
    token already last the session's length for exactly this reason. With only
    one window, a party who dropped at minute twenty — or merely refreshed the
    tab — held a credential valid until the end and could not be handed another.

    Opens with the join window rather than earlier: the room's own token is not
    valid before it, so a door issued sooner would open onto nothing.
    """
    opens, _ = join_window(starts_at, duration_minutes, opens_before=opens_before)
    return opens, session_ends_at(starts_at, duration_minutes) + closes_after


def within_door_window(
    starts_at: dt.datetime,
    duration_minutes: int,
    now: dt.datetime,
    *,
    opens_before: dt.timedelta,
    closes_after: dt.timedelta,
) -> bool:
    """Whether a door may be issued at ``now``. Half-open, like the join window:
    the window's last instant is already over."""
    opens, closes = door_window(
        starts_at, duration_minutes, opens_before=opens_before, closes_after=closes_after
    )
    return opens <= now < closes


def within_join_window(
    starts_at: dt.datetime, duration_minutes: int, now: dt.datetime, *, opens_before: dt.timedelta
) -> bool:
    """Whether ``now`` is inside the window.

    **Half-open**: the closing instant is already too late, so this and
    :func:`window_has_closed` partition the timeline with no instant belonging to
    both. Without that a settlement running exactly on the boundary could mark a
    party absent in the same second they were still allowed to arrive.
    """
    opens, closes = join_window(starts_at, duration_minutes, opens_before=opens_before)
    return opens <= now < closes


def window_has_closed(starts_at: dt.datetime, duration_minutes: int, now: dt.datetime) -> bool:
    """Whether the outcome is decidable yet. The exact complement of the upper
    bound above, written as its own function because the settlement asks the
    question in SQL and the two must agree on the boundary."""
    return now >= join_closes_at(starts_at, duration_minutes)


#: Venues whose provider reports who was in the room (#382, owner 2026-10-08).
#: For these, attendance is presence; everywhere else it is the Join press.
PRESENCE_REPORTING = frozenset({MeetingProvider.DAILY})


def presence_decides(provider: str | None, *, has_room: bool) -> bool:
    """Whether a session's attendance is what the provider saw.

    **Only when a room exists.** A Daily session whose room was never created
    (provisioning leaves it null rather than failing the booking) has nowhere
    anybody can be seen, so the press decides; otherwise every party would be
    settled absent and the wrong person refunded. The settlement repeats this
    in SQL, and a test holds the two together.
    """
    return has_room and provider in PRESENCE_REPORTING


#: Presses of Join or Rejoin since Daily last saw a party that mean the call is
#: not opening for them (decision 392). The 20 Dec loop showed on the second
#: press, seconds after the first: Daily's page quit before the join and sent
#: them back to the session page.
ENTRY_TROUBLE_PRESSES = 2

#: How long one unanswered press may go before it counts as trouble (decision
#: 392). Longer than the slowest real join since cutover (a little over four
#: minutes, people on Daily's camera check), so one press alone is not a false
#: alarm.
ENTRY_TROUBLE_AFTER = dt.timedelta(minutes=5)


def entry_trouble_applies(
    *,
    status: object,
    provider: str | None,
    has_room: bool,
    starts_at: dt.datetime,
    duration_minutes: int,
    now: dt.datetime,
    opens_before: dt.timedelta,
) -> bool:
    """Whether entry trouble is asked at all, and a move to Meet offered
    (decision 392): a confirmed session where Daily reports who reached the
    room, while arrivals are open. After them the session settles, so a move
    could change nothing; a moved session is no longer on Daily. One rule for
    the session read and the move."""
    return (
        SessionStatus(str(status)) is SessionStatus.CONFIRMED
        and presence_decides(provider, has_room=has_room)
        and within_join_window(starts_at, duration_minutes, now, opens_before=opens_before)
    )


#: The call page's reported problems that are entry trouble at once (decision
#: 393): the call would not open, or the browser blocked the camera or
#: microphone for our site only, which Google Meet asks again from scratch.
#: Blocked by the system, in use elsewhere or not found follow the person into
#: Meet, and `closed` is the window, so those are recorded and never counted.
COUNTED_CALL_PROBLEMS = frozenset(
    {
        CallProblem.JOIN_ERROR,
        CallProblem.LOAD_FAILED,
        CallProblem.BROWSER_UNSUPPORTED,
        CallProblem.CAM_BLOCKED_SITE,
    }
)

#: Counted even while the person is in the room: Daily lets them in with no
#: camera or microphone, so being there is no sign the call works.
IN_ROOM_CALL_PROBLEMS = frozenset({CallProblem.CAM_BLOCKED_SITE})


#: How many tokens, and separately how many reports, one person may ask of the
#: call page's endpoints per window (decision 393): a page asks one of each per
#: join attempt, so this is far above real use and only stops a loop or a script.
CALL_PAGE_REQUESTS_PER_WINDOW = 30
CALL_PAGE_WINDOW_SECONDS = 60.0
#: People tracked at once; past it the least recent is forgotten, which can only
#: allow a request, never refuse one wrongly.
CALL_PAGE_KEYS = 10_000


def counted_problem(outcome: CallOutcome, problem: CallProblem | None) -> CallProblem | None:
    """The report's problem if it counts as entry trouble, else ``None``.
    **By problem, not outcome**: the call page sends every failure but a load
    failure as ``join_error`` with its problem; a failure with none is its
    outcome's own."""
    if outcome in (CallOutcome.JOINED, CallOutcome.LEFT):
        return None
    found = problem or CallProblem(outcome.value)
    return found if found in COUNTED_CALL_PROBLEMS else None


def has_entry_trouble(
    *,
    presses: int,
    pending_since: dt.datetime | None,
    reported: str | None,
    in_room: bool,
    now: dt.datetime,
) -> bool:
    """Whether a party cannot get into the call (decisions 392, 393).

    A reported problem in `IN_ROOM_CALL_PROBLEMS` is trouble wherever they
    are. Otherwise only while not in the room now: a reported problem in
    `COUNTED_CALL_PROBLEMS`, or presses Daily has not answered, two of them or
    one five minutes old. ``presses``, ``pending_since`` and ``reported``
    are the participant row's ``entry_attempts``, ``entry_pending_since`` and
    ``call_trouble_type``. Whether the rule applies at all is
    `entry_trouble_applies`.
    """
    if reported in IN_ROOM_CALL_PROBLEMS:
        return True
    if in_room:
        return False
    if reported in COUNTED_CALL_PROBLEMS:
        return True
    if pending_since is None or presses < 1:
        return False
    return presses >= ENTRY_TROUBLE_PRESSES or now - pending_since >= ENTRY_TROUBLE_AFTER


#: How long a session may wait for Daily's meeting records before it settles on
#: what is known (#382). Unreachable records hold a session back, because
#: settling on silence would brand both parties absent; a day bounds that, so
#: a lasting outage cannot leave a session unsettled forever.
PRESENCE_RECORDS_PATIENCE = dt.timedelta(hours=24)


#: How long after arrivals stop before Daily's records are trusted (#393).
#: Daily "generally do[es] not write a 'meeting join' record until a user has
#: stayed in a room for at least 10 seconds", and join times have ~15-second
#: granularity (docs.daily.co, Meetings). Read at the boundary, a party who
#: arrived at the last moment looks absent, so the session waits this out.
PRESENCE_RECORDS_LAG = dt.timedelta(minutes=2)


def records_written(join_closed_at: dt.datetime, now: dt.datetime) -> bool:
    """Whether Daily has had time to write every in-time join to its records."""
    return now - join_closed_at >= PRESENCE_RECORDS_LAG


def waits_for_records(join_closed_at: dt.datetime, now: dt.datetime) -> bool:
    """Whether a session whose records could not be read should wait another run."""
    return now - join_closed_at < PRESENCE_RECORDS_PATIENCE


def outcome(*, mentor_attended: bool, mentee_attended: bool) -> SessionStatus:
    """``COMPLETED`` only when **both named parties** are recorded present.

    **The two parties are named rather than counted**, and that is the
    correction. The first version took an iterable and asked whether anybody in
    it was absent, which is a different question with the same answer in the
    ordinary case and a wrong one at the edges: a session with *one* participant
    row, or with none at all, contains nobody who is absent and was therefore
    reported as `completed`. `sessions` is 1:1 between exactly one mentor and
    one mentee by design (package D4), so the expected set is knowable and there
    is no reason to infer it from the rows that happen to exist.

    **A missing row is ``False``, not unknown.** By the time this is asked the
    join window has shut, so there is nothing further to learn: somebody with no
    attendance record did not record attending.

    **The rule is *both*, not *either*, and the asymmetry is the product's.** A
    session one party attended alone did not happen, whichever party it was —
    the mentee sitting in an empty room and the mentor sitting in one are the
    same outcome for the session, and the two are told apart by the
    *participants'* statuses and by the event's reason code rather than by the
    session's status.

    ``NO_SHOW`` here is not `AttendanceStatus.NO_SHOW`: this one says the session
    did not happen, that one says a named person did not arrive.

    **What it does not decide is whether the two were ever there at the same
    time.** Both parties can be recorded present without the session having
    happened — one arriving as the other leaves — and nothing here can see that,
    because a press of Join records an intention to attend rather than an
    attendance. That is a known limit, not an oversight; see the module
    docstring.

    **The settlement does not call this**, and that is the one thing here worth
    being uneasy about. It decides the same question set-based in SQL, because a
    per-session loop would make a partial settlement reachable — a session saying
    `completed` while its participants still say `pending`. So the rule exists
    twice, which non-negotiable #8 calls a defect unless the copies are pinned by
    a test that fails when they diverge. **They were not pinned well enough:**
    `test_the_settlement_agrees_with_the_rule` drove only sessions created
    through booking, which always have both rows, so it never reached the case
    the two disagreed on. It now drives the missing-row cases too.

    **The migration transform calls this directly** for a legacy `completed`
    session with a tracker (settled decision 306), so migrated and post-cutover
    sessions follow one rule.
    """
    return SessionStatus.COMPLETED if mentor_attended and mentee_attended else SessionStatus.NO_SHOW


def absent_party(*, mentor_attended: bool, mentee_attended: bool) -> SessionParty | None:
    """The one party who missed a session, or ``None``.

    ``None`` when both came, and when **both** missed: nobody can be singled
    out then. The one place "who missed it" is decided — the settlement's reason
    code and the no-show refund (decision 229) both read it, so they cannot
    disagree about which party failed to turn up.
    """
    if mentor_attended == mentee_attended:
        return None
    return SessionParty.MENTEE if mentor_attended else SessionParty.MENTOR
