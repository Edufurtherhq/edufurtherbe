"""Scheduler callbacks: session reminders and the runtime jobs QStash delivers."""

from __future__ import annotations

import datetime as dt
import json
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from app.api.deps.core import SessionDep, _configured, get_job_engine, logger
from app.api.deps.sessions import _calendar, _reminder_callback_url, callback_url
from app.api.schemas.jobs import RuntimeJobRead
from app.core.errors import (
    AuthenticationError,
    ValidationError,
)
from app.core.wiring import wired
from app.domain.notifications import (
    LAST_REMINDER_KIND,
    REMINDER_OFFSETS,
    SESSION_REMINDER_KINDS,
)
from app.domain.sessions import EXPIRY_KIND
from app.domain.suggestions import SUGGESTION_REMINDER_KIND
from app.infra.clients.daily_presence import (
    departure_from,
    sighting_from,
    verify_daily_signature,
)
from app.infra.clients.notifications import live_notifier
from app.infra.clients.scheduler import (
    UntrustedCallbackError,
    verify_callback,
)

# `get_session` is aliased: this module already has one, and it is the **database
# session** dependency at line 142. Two callables with that name in one file is a
# collision a reader resolves by scrolling, and the wrong one is a plausible
# mistake rather than an obvious error — `bubble_id` shadowed a local the same
# way in the M4 transform and raised `UnboundLocalError` far from the edit.
from app.infra.db.outbox import drain
from app.infra.db.session_writer import (
    add_meet_link,
    expire_requests,
    observe_departure,
    observe_presence,
    on_ended,
    remind_before_session,
    remind_if_still_waiting,
    remind_suggestion,
)
from app.infra.jobs.manifest import RUNTIME_JOB_NAMES, schedule_id
from app.infra.jobs.runner import RuntimeJobs


def qstash_message_id(request: Request) -> str | None:
    """QStash's id for this delivery, logged with its outcome so the line can be
    matched to the delivery in QStash's console."""
    return request.headers.get("Upstash-Message-Id")


async def verified_qstash_body(request: Request, url: str | None) -> bytes:
    """The raw body, once QStash is proved to have signed it for ``url``.

    The one verification every QStash callback runs (decision 139): the issuer,
    the destination and the body hash. **Unconfigured refuses everything**, a
    missing signing key or destination alike: an endpoint that waved requests
    through would be quietly open, where one that rejects them is visibly broken.
    Raises :class:`AuthenticationError`, answered `401`.
    """
    settings = _configured(request)
    keys = tuple(
        key.get_secret_value()
        for key in (settings.qstash_current_signing_key, settings.qstash_next_signing_key)
        if key is not None
    )
    if not keys or not url:
        raise AuthenticationError("callback verification is not configured")
    body = await request.body()
    try:
        verify_callback(
            token=request.headers.get("Upstash-Signature", ""),
            body=body,
            url=url,
            signing_keys=keys,
        )
    except UntrustedCallbackError as exc:
        raise AuthenticationError(str(exc)) from exc
    return body


async def reminder_callback(request: Request, session: SessionDep) -> bool:
    """Verify the caller is QStash, then fire the reminder if it is still owed.

    **The signature is the whole authorization**, so it is checked before the
    body is parsed as anything — a payload that has not been proved authentic is
    input, not instruction.

    Raises :class:`AuthenticationError` rather than a bespoke status, so this
    endpoint answers `401` through the same handler as everything else. A caller
    who cannot prove who they are has not been *refused permission*; there is
    nobody to refuse.
    """
    settings = _configured(request)
    body = await verified_qstash_body(request, _reminder_callback_url(request))

    payload = json.loads(body or b"{}")
    session_id = payload.get("session_id")
    kind = payload.get("kind")
    known = kind in REMINDER_OFFSETS or kind in SESSION_REMINDER_KINDS
    if not session_id or not (known or kind in (SUGGESTION_REMINDER_KIND, EXPIRY_KIND)):
        raise ValidationError("not a reminder callback")

    # **Two kinds, one callback.** They differ in what they require: a response
    # reminder is only sent while the request is still unanswered, a session
    # reminder only while the session is still going ahead. Dispatching on the
    # kind keeps that in one place rather than in two endpoints that would drift.
    #
    # **The review reminder is deliberately not here.** It is a sweep, not a
    # scheduled callback — see `remind_unreviewed`, and the measurement that put
    # it there.
    if kind in SESSION_REMINDER_KINDS:
        queued = await remind_before_session(session, UUID(str(session_id)), str(kind))
    elif kind == EXPIRY_KIND:
        # **The request's deadline** (owner, 2026-10-13): expired now, through
        # the sweep's own code, if it is still unanswered and past it. Without
        # a calendar here: the status commits first and the event is released
        # after (below), so Google never cancels an invite for a request a
        # failed commit leaves pending.
        queued = (
            await expire_requests(
                session,
                now=dt.datetime.now(dt.UTC),
                session_ids=[UUID(str(session_id))],
            )
            > 0
        )
    elif kind == SUGGESTION_REMINDER_KIND:
        # A suggested time's hold is about to lapse (#339): nudged only while
        # the offer is still unbooked and still held.
        queued = await remind_suggestion(session, UUID(str(session_id)), str(kind))
    else:
        queued = await remind_if_still_waiting(session, UUID(str(session_id)), str(kind))
    # **Committed before anything is sent**, as the sweep does: if the send dies
    # the row stays pending and the hourly sweep delivers it instead.
    await session.commit()
    notifier = wired(request.app.state, "notifier", lambda: live_notifier(settings))
    # An expiry's emails are not drained here: `SendWhatWasQueued` sends exactly
    # the rows this request queued once the response has gone, and a drain by
    # session would also send that session's other pending rows.
    # So are its push rows ("starting soon" rides the last reminder, decision
    # 312): that middleware sends every push row a request queued.
    if queued and notifier is not None and kind != EXPIRY_KIND:
        # **The callback is the moment, so it sends** (Codex on #397). The
        # outbox is otherwise drained only by the hourly settlement, which put a
        # five-minute reminder half an hour into the session. Only the rows this
        # callback queued; everything else stays the sweep's.
        await drain(
            session,
            notifier=notifier,
            now=dt.datetime.now(dt.UTC),
            settings=settings,
            entity_id=UUID(str(session_id)),
            kind=str(kind),
        )
        await session.commit()
    if queued and kind == EXPIRY_KIND:
        # The expired request's calendar event, after its status committed. A
        # refusal keeps the id for the hourly `retry_releases` (#423).
        await on_ended(session, UUID(str(session_id)), calendar=_calendar(request))
        await session.commit()
    if queued and kind == LAST_REMINDER_KIND:
        # **The Meet arrives with the last reminder** (#384), after the email
        # has gone so a slow Google never delays it. A failure leaves the link
        # empty, and the first press of Join tries again.
        #
        # **Only when the reminder went out**, which means a still-confirmed
        # session (Codex on #402): a callback QStash delivers after settlement
        # finds the outcome decided, and a Meet made then is a way in after the
        # fact. Join and the door keep their wider rule, for a party who
        # pressed Join in time.
        await add_meet_link(session, UUID(str(session_id)), calendar=_calendar(request))
        await session.commit()
    return queued


ReminderCallbackDep = Annotated[bool, Depends(reminder_callback)]


async def daily_presence_callback(request: Request, session: SessionDep) -> bool:
    """Verify the caller is Daily, then record who it saw in the room (#382).

    **The signature is the whole authorization**, checked against the raw body
    before anything is parsed, because what this writes is attendance: a forged
    join would mark a party present and move a refund.

    Unconfigured refuses everything, as the QStash callback does. Once verified,
    anything that is not a complete ``participant.joined`` or
    ``participant.left`` (Daily's creation check, other event types) is
    acknowledged and records nothing: refusing it
    would count as a failed delivery, and three of those switch the webhook off.
    """
    secret = _configured(request).daily_webhook_secret
    # Empty refuses too, whatever the config layer allowed: an HMAC under an
    # empty key is one any caller can compute (security review, #382).
    if secret is None or not secret.get_secret_value().strip():
        raise AuthenticationError("daily webhook verification is not configured")
    body = await request.body()
    try:
        verify_daily_signature(
            secret=secret.get_secret_value(),
            timestamp=request.headers.get("X-Webhook-Timestamp", ""),
            body=body,
            signature=request.headers.get("X-Webhook-Signature", ""),
        )
    except UntrustedCallbackError as exc:
        raise AuthenticationError(str(exc)) from exc
    try:
        event = json.loads(body or b"{}")
    except ValueError:
        return False
    if not isinstance(event, dict):
        return False
    if (departure := departure_from(event)) is not None:
        recorded = await observe_departure(session, departure)
    elif (sighting := sighting_from(event)) is not None:
        recorded = await observe_presence(session, sighting)
    else:
        return False
    await session.commit()
    return recorded


DailyPresenceDep = Annotated[bool, Depends(daily_presence_callback)]


class RuntimeJobRequest(BaseModel):
    """The complete body QStash sends to a recurring job endpoint."""

    model_config = ConfigDict(extra="forbid", strict=True)

    job_id: str


async def runtime_job_delivery(job_name: str, request: Request) -> RuntimeJobRead:
    """Verify raw QStash bytes, then parse and call the shared job runner."""
    settings = _configured(request)
    body = await verified_qstash_body(
        request, callback_url(request, f"/api/v1/internal/jobs/{job_name}")
    )

    if job_name not in RUNTIME_JOB_NAMES:
        raise ValidationError("unknown runtime job")
    try:
        payload = RuntimeJobRequest.model_validate_json(body)
    except PydanticValidationError as exc:
        raise ValidationError("not a runtime job callback") from exc
    if payload.job_id != schedule_id(settings.environment, job_name):
        raise ValidationError("job_id does not match this environment and endpoint")

    message_id = qstash_message_id(request)
    logger.info(
        "runtime job delivery",
        extra={
            "job_name": job_name,
            "job_id": payload.job_id,
            "upstash_message_id": message_id,
        },
    )
    # Every delivery shares one engine, so jobs that overlap share one budget.
    runner = wired(
        request.app.state,
        "runtime_jobs",
        lambda: RuntimeJobs(
            settings, engine=wired(request.app.state, "job_engine", get_job_engine)
        ),
    )
    result = await runner.run(job_name, job_id=payload.job_id, message_id=message_id)
    return RuntimeJobRead(
        job=result.name, job_id=result.job_id, status=result.status, counts=result.counts
    )


RuntimeJobDep = Annotated[RuntimeJobRead, Depends(runtime_job_delivery)]
