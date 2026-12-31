"""Every failure leaves this service in one shape: RFC 9457 Problem Details.

    {"type": "about:blank", "title": "Not Found", "status": 404, "detail": "..."}

A standard rather than a bespoke envelope, because the Next.js client can handle
one shape uniformly and because the shape that ships first is the one every
client encodes — tier 2 says to decide this before the *second* endpoint exists,
not the tenth.

**Status codes are chosen here and nowhere else.** ``domain`` raises
``AppError`` subclasses that know nothing about HTTP, which is what lets a
domain rule be unit-tested without a request and reused by the ETL, which has no
request at all.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import structlog
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.types import Send

from app.api.request_id import HEADER as REQUEST_ID_HEADER
from app.core.errors import (
    AccountExistsError,
    AlreadyReviewedError,
    AnalyticsUpstreamError,
    AnalyticsWindowError,
    AppError,
    AuthenticationError,
    BookingLimitReachedError,
    BookingNeedsOnboardingError,
    BookingOverlapError,
    BookingWithMentorExistsError,
    ConfigurationError,
    ConflictError,
    DatabaseBusyError,
    EmailLineConflictError,
    EmailLineInvalidError,
    EmailNotFoundError,
    EmailNotSetUpError,
    FileTooLargeError,
    FileTypeNotAllowedError,
    FileUnavailableError,
    ForbiddenError,
    InsufficientCreditError,
    InviteForNewAccountsError,
    JoinWindowClosedError,
    LinkPlatformTakenError,
    MentorApplicationDecidedError,
    MentorApplicationDeclinedError,
    MentorApplicationIncompleteError,
    MentorApplicationNotSubmittedError,
    MentorPausedThemselvesError,
    MissedReasonAlreadySentError,
    MissedReasonNotYoursError,
    MoveTooLateError,
    NoEntryTroubleError,
    NoMeetFallbackError,
    NotConnectedError,
    NotDailyError,
    NotFoundError,
    OnboardingIncompleteError,
    PendingUploadLimitReachedError,
    PreviewEndedError,
    PreviewNotFoundError,
    PreviewUserNotFoundError,
    PushUnavailableError,
    RateLimitedError,
    ReadOnlyViewAsError,
    RecipientClosedError,
    RecipientPausedError,
    ReminderAlreadySentError,
    ReminderMenteeOnlyError,
    RemindersUnavailableError,
    RequestNotPendingError,
    ReviewIntervalError,
    RoomNotOpenError,
    ServiceUnavailableError,
    SessionNotMissedError,
    SessionTypeLimitReachedError,
    UpstreamError,
    VideoAlreadyReceivedError,
    VideoNotReviewableError,
    VideoUploadUnavailableError,
    WebsiteLimitReachedError,
    WrapLetterSealedError,
    WritingAssistUnavailableError,
)
from app.core.errors import ValidationError as DomainValidationError
from app.core.reporting import UNMATCHED_ROUTE, ErrorContext, member_on, reporting
from app.domain.ports import ErrorReporter

CONTENT_TYPE = "application/problem+json"


async def send_problem(send: Send, status_code: int, body: bytes) -> None:
    """Send a ready-made problem document from raw ASGI middleware.

    For a refusal made before the application runs (the body limit, the origin
    lock), where the handlers registered below cannot reach.
    """
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", CONTENT_TYPE.encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# Every deliberate error, mapped once.
#
# `NotFoundError` covers both "does not exist" and "not yours" — the house
# convention conflates them, because distinguishing them tells anyone who can
# enumerate ids which ones are real.
STATUS_BY_ERROR: dict[type[AppError], int] = {
    AuthenticationError: status.HTTP_401_UNAUTHORIZED,
    NotFoundError: status.HTTP_404_NOT_FOUND,
    # Only where the caller already knows the row exists (`ForbiddenError`).
    ForbiddenError: status.HTTP_403_FORBIDDEN,
    ConflictError: status.HTTP_409_CONFLICT,
    DomainValidationError: status.HTTP_422_UNPROCESSABLE_CONTENT,
    RateLimitedError: status.HTTP_429_TOO_MANY_REQUESTS,
    # **502, not 503.** The fault is always upstream — a provider refused, was
    # unreachable, or answered in a shape we cannot use. 503 would claim *this*
    # service is unavailable and invite a retry against a request that will fail
    # the same way.
    UpstreamError: status.HTTP_502_BAD_GATEWAY,
    # 503: a feature switched off, unconfigured or out of reach here, which is
    # ours (decisions 267, 312, 331, 372). Each subclass keeps its own type.
    ServiceUnavailableError: status.HTTP_503_SERVICE_UNAVAILABLE,
    # 423: the email exists, but its lines are locked until its template is
    # the shared one (PRD 28).
    EmailNotSetUpError: status.HTTP_423_LOCKED,
}

# The `type` slot, used for the first time here.
#
# **Settled decision #110 left this open and named the condition.** It shipped a
# `409` with no machine-readable reason because there was exactly one refusal to
# distinguish, and recorded: *"A second refusal exists. Then the 409 needs a
# machine-readable reason and the `type` slot in the RFC 9457 envelope is where
# it goes — additive, so nothing shipped here blocks it."* `POST /reviews` is
# that second refusal, twice over: one terminal, one that resolves with time,
# and a client that cannot tell them apart either retries forever or gives up
# on a review it could have written next month.
#
# **Relative URIs, resolved against the API root.** RFC 9457 permits them and
# they stay correct across environments, where an absolute URL would either
# name a host that differs per deployment or a documentation site that has to
# exist. The strings are a published contract: a client branches on them, so
# they are stable in the way a status code is.
#
# **Mapped here rather than raised with the error**, because this module is
# where transport concerns live — `core/errors.py` names conditions and knows
# nothing about problem documents, the same split that keeps `domain/` testable
# without a request.
#: The `409` a declined mentor's booking-setup write answers (owner, 2026-10-20).
DECLINED_CONFLICT = (
    "`/problems/mentor-application-declined`: your mentor application was "
    "declined, so your booking setup is read-only: session types with their "
    "windows and questions, hours, calendar connect, conferencing and the "
    "booking rules. Your profile stays editable. On a mentor-profile write, "
    "`fields` names the booking rules it would have changed; elsewhere it is empty."
)


def with_declined(
    responses: Mapping[int | str, Mapping[str, Any]],
) -> dict[int | str, dict[str, Any]]:
    """`responses` documenting the declined `409` too, beside any `409` they
    already describe rather than over it."""
    documented = {code: dict(response) for code, response in responses.items()}
    _described(documented, status.HTTP_409_CONFLICT, DECLINED_CONFLICT)
    return documented


def retry_after_header(description: str) -> dict[str, object]:
    """The OpenAPI `headers` entry of a response carrying `Retry-After`
    (`core.errors.retry_after`): whole seconds, at least one."""
    return {
        "Retry-After": {"description": description, "schema": {"type": "integer", "minimum": 1}}
    }


#: How a cap's `409` names its limit: the `LimitReachedError` member, one
#: phrase for every route that documents one.
LIMIT_MEMBER = "the problem's `limit` says how many"


def rate_limited(reason: str) -> dict[int | str, dict[str, Any]]:
    """The `429` a route that can raise `RateLimitedError` documents: the
    problem type, `reason`, and the `Retry-After` header, one shape for all
    (`test_rate_limited_routes_document_429`)."""
    return {
        status.HTTP_429_TOO_MANY_REQUESTS: {
            "description": (
                f"`/problems/rate-limited`: {reason} `Retry-After` says how many "
                "seconds until the next is allowed."
            ),
            "headers": retry_after_header("Whole seconds until the next is allowed."),
        }
    }


def limit_refused(most: int) -> dict[int | str, dict[str, Any]]:
    """The `422` of a list whose `limit` runs from 1 to ``most``."""
    return {
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": f"`limit` is not a whole number from 1 to {most}."
        }
    }


TYPE_BY_ERROR: dict[type[AppError], str] = {
    AccountExistsError: "/problems/account-exists",
    InviteForNewAccountsError: "/problems/invite-for-new-accounts",
    InsufficientCreditError: "/problems/insufficient-credit",
    OnboardingIncompleteError: "/problems/onboarding-incomplete",
    BookingNeedsOnboardingError: "/problems/booking-needs-onboarding",
    MentorApplicationIncompleteError: "/problems/mentor-application-incomplete",
    MentorApplicationDecidedError: "/problems/mentor-application-decided",
    MentorApplicationNotSubmittedError: "/problems/mentor-application-not-submitted",
    MentorApplicationDeclinedError: "/problems/mentor-application-declined",
    MentorPausedThemselvesError: "/problems/mentor-paused-themselves",
    LinkPlatformTakenError: "/problems/link-platform-taken",
    WebsiteLimitReachedError: "/problems/website-limit-reached",
    SessionTypeLimitReachedError: "/problems/session-type-limit-reached",
    AlreadyReviewedError: "/problems/review-already-exists",
    ReviewIntervalError: "/problems/review-interval-not-elapsed",
    BookingOverlapError: "/problems/booking-overlap",
    BookingWithMentorExistsError: "/problems/booking-with-mentor-exists",
    BookingLimitReachedError: "/problems/booking-limit-reached",
    PendingUploadLimitReachedError: "/problems/pending-upload-limit-reached",
    MoveTooLateError: "/problems/move-too-late",
    JoinWindowClosedError: "/problems/join-window-closed",
    RoomNotOpenError: "/problems/room-not-open",
    NotDailyError: "/problems/not-daily",
    NoEntryTroubleError: "/problems/no-entry-trouble",
    NoMeetFallbackError: "/problems/no-meet-fallback",
    MissedReasonNotYoursError: "/problems/missed-reason-not-yours",
    SessionNotMissedError: "/problems/session-not-missed",
    MissedReasonAlreadySentError: "/problems/missed-reason-already-sent",
    ReminderMenteeOnlyError: "/problems/reminder-mentee-only",
    RequestNotPendingError: "/problems/request-not-pending",
    ReminderAlreadySentError: "/problems/reminder-already-sent",
    WrapLetterSealedError: "/problems/wrap-letter-sealed",
    RateLimitedError: "/problems/rate-limited",
    NotConnectedError: "/problems/not-connected",
    RecipientPausedError: "/problems/recipient-paused",
    RecipientClosedError: "/problems/recipient-closed",
    DatabaseBusyError: "/problems/service-busy",
    WritingAssistUnavailableError: "/problems/writing-assist-unavailable",
    PushUnavailableError: "/problems/push-unavailable",
    FileTooLargeError: "/problems/file-too-large",
    FileTypeNotAllowedError: "/problems/file-type-not-allowed",
    FileUnavailableError: "/problems/file-unavailable",
    PreviewUserNotFoundError: "/problems/preview-user-not-found",
    PreviewEndedError: "/problems/preview-ended",
    PreviewNotFoundError: "/problems/preview-not-found",
    ReadOnlyViewAsError: "/problems/read-only-view-as",
    EmailNotFoundError: "/problems/email-not-found",
    EmailNotSetUpError: "/problems/email-not-set-up",
    EmailLineConflictError: "/problems/email-line-conflict",
    EmailLineInvalidError: "/problems/email-line-invalid",
    AnalyticsWindowError: "/problems/analytics-window",
    AnalyticsUpstreamError: "/problems/analytics-upstream",
    VideoAlreadyReceivedError: "/problems/video-already-received",
    VideoNotReviewableError: "/problems/video-not-reviewable",
    VideoUploadUnavailableError: "/problems/video-upload-unavailable",
    RemindersUnavailableError: "/problems/reminders-unavailable",
}

# An operator fault, never a caller fault. Mapping a missing setting to a 4xx
# would tell the caller to fix their request when nothing about it is wrong.
OPERATOR_ERROR = status.HTTP_500_INTERNAL_SERVER_ERROR


def problem(
    *,
    status_code: int,
    title: str,
    detail: str | None = None,
    type_: str = "about:blank",
    errors: list[dict[str, str]] | None = None,
    members: dict[str, object] | None = None,
) -> JSONResponse:
    """Build a Problem Details response.

    `errors` is the RFC 9457 extension for field-level problems, sent on every
    422 and on nothing else (settled decision #195).
    """
    body: dict[str, object] = {"type": type_, "title": title, "status": status_code}
    if detail:
        body["detail"] = detail
    if errors is not None:
        body["errors"] = errors
    # Extension members a problem type carries (#197), never overriding the
    # standard ones.
    for name, value in (members or {}).items():
        body.setdefault(name, value)
    return JSONResponse(status_code=status_code, content=body, media_type=CONTENT_TYPE)


#: Where a parameter that is not the body lives. Its pointer is the location
#: then the name, `/query/limit`, so a body field and a parameter never share
#: a pointer — the body's own fields start at the root.
PARAMETER_LOCATIONS = frozenset({"query", "path", "header", "cookie"})


def json_pointer(tokens: tuple[object, ...] | list[object]) -> str:
    """An RFC 6901 JSON Pointer: each token escaped, `~` as `~0` then `/` as `~1`."""
    return "".join("/" + str(t).replace("~", "~0").replace("/", "~1") for t in tokens)


def pointer(loc: tuple[object, ...] | list[object]) -> str:
    """Where a validation error is, as a client can resolve it.

    **Into the body for a body field** — `/answers/0/text` is the JSON Pointer a
    client applies to what it sent. **Location then name for a parameter** —
    `/query/limit`, `/path/user_id` — because a parameter is not in the body.
    """
    if not loc:
        return ""
    where, *rest = loc
    if where in PARAMETER_LOCATIONS:
        return json_pointer([where, *rest])
    return json_pointer(rest)


def _in_body(loc: tuple[object, ...], body: object) -> tuple[object, ...]:
    """``loc`` without the tag Pydantic adds inside a tagged union: the branch
    it chose (``partner`` in ``/partner/name``) is no field of what was sent."""
    if len(loc) > 2 and loc[0] == "body" and isinstance(body, dict) and loc[1] not in body:
        return (loc[0], *loc[2:])
    return loc


#: A tagged union's own two refusals, in our words: Pydantic's name no field,
#: and repeat what was sent beside the names of our classes.
_TAG_REFUSALS = {
    "union_tag_not_found": "Field required",
    "union_tag_invalid": "Input should be one of the documented values",
}


def _refused(error: dict[str, Any], body: object) -> tuple[tuple[object, ...], str]:
    """Where one validation error is in what was sent, and its message."""
    loc = tuple(error.get("loc", ()))
    if message := _TAG_REFUSALS.get(str(error.get("type"))):
        field = str(error.get("ctx", {}).get("discriminator", "")).strip("'")
        return (*loc, field), message
    return _in_body(loc, body), str(error.get("msg", ""))


def _problem_type(exc: Exception) -> str:
    """The problem type for a refusal, or the default when it has none.

    Most errors have none and should not: a type is a promise that a client may
    branch on the value, and inventing one per error would publish a vocabulary
    nobody maintains. Only a refusal a caller must respond to *differently* earns
    one.
    """
    for error_type, uri in TYPE_BY_ERROR.items():
        if isinstance(exc, error_type):
            return uri
    return "about:blank"


async def handle_app_error(request: Request, exc: Exception) -> JSONResponse:
    """Map a deliberate domain error to its response; **a 500 among them is
    reported** like any unhandled error (`report_server_error`). A 4xx, and a
    deliberate 502 or 503 (an upstream or a switched-off feature answering as
    designed), never are."""
    response = _app_error_response(exc)
    if response.status_code == OPERATOR_ERROR:
        report_server_error(request, exc)
    return response


def _app_error_response(exc: Exception) -> JSONResponse:
    """The response a deliberate domain error maps to.

    ``ConfigurationError`` is handled apart from the table and **its detail is
    withheld**: it names settings, and a message like "SUPABASE_JWKS_URL
    is unset" tells an anonymous caller what this service is wired to.
    """
    if isinstance(exc, ConfigurationError):
        return problem(
            status_code=OPERATOR_ERROR,
            title="Internal Server Error",
            detail="The service is misconfigured.",
        )

    for error_type, code in STATUS_BY_ERROR.items():
        if isinstance(exc, error_type):
            # Neither the title nor the detail varies with the cause for a 401:
            # the class name would say as much as a message would.
            # A typed one (an ended preview) adds its type and members, which
            # name the preview, never the token.
            if code == status.HTTP_401_UNAUTHORIZED:
                return problem(
                    status_code=code,
                    title="Unauthorized",
                    type_=_problem_type(exc),
                    members=exc.problem_members() if isinstance(exc, AppError) else None,
                )
            # **The exception's own name, not the key it matched.** They are the
            # same for every error with no subclass, and different for exactly the
            # two the `type` slot exists to tell apart — which would otherwise
            # both render `ConflictError` in the one field a human reads.
            response = problem(
                status_code=code,
                title=(exc.problem_title() if isinstance(exc, AppError) else None)
                or type(exc).__name__,
                detail=str(exc) or None,
                type_=_problem_type(exc),
                # **Every 422 carries `errors`**, empty when the refusal is about
                # the request as a whole: one shape, so a client reads the list
                # without first asking whether it is there.
                errors=(
                    (exc.problem_errors() if isinstance(exc, DomainValidationError) else [])
                    if code == status.HTTP_422_UNPROCESSABLE_CONTENT
                    else None
                ),
                members=exc.problem_members() if isinstance(exc, AppError) else None,
            )
            # Headers a refusal carries, such as a rate limit's `Retry-After`.
            if isinstance(exc, AppError):
                response.headers.update(exc.problem_headers())
            return response

    # An `AppError` subclass nobody mapped. 500 rather than a guessed 4xx: an
    # unmapped error is a gap in this table, and reporting it as the caller's
    # fault would hide that.
    return problem(status_code=OPERATOR_ERROR, title="Internal Server Error")


def database_busy_handler(
    machine_routes: tuple[str, ...],
) -> Callable[[Request, Exception], Awaitable[JSONResponse]]:
    """Answers a request that found no database connection free in time: a `503`
    to try again after, not a `500`.

    Under ``machine_routes`` it carries **no `Retry-After`**: QStash takes the
    header over its own schedule, and would spend a job's retries in seconds
    rather than half an hour. And it is an error in the log, not a warning,
    because no person is there to notice.
    """

    async def handle(request: Request, _exc: Exception) -> JSONResponse:
        machine = request.url.path.startswith(machine_routes)
        logging.getLogger(__name__).log(
            logging.ERROR if machine else logging.WARNING,
            "no database connection free serving %s %s",
            request.method,
            route_template(request),
        )
        response = _app_error_response(
            DatabaseBusyError("The service is busy. Try again in a moment.")
        )
        if machine:
            del response.headers["Retry-After"]
        return response

    return handle


async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
    """Anything nobody anticipated, still in the one shape.

    **Without this, an unhandled exception leaves as `text/plain`
    "Internal Server Error"** — Starlette's default — which breaks this module's
    whole promise and, worse, breaks it precisely in a client's error path,
    where a JSON parse failure turns one fault into two. Found by pointing the
    application at a database that had not been migrated: the missing table
    raised `ProgrammingError`, and the response was plain text.

    **The detail is withheld, deliberately.** A database error names tables and
    columns, a driver error can name a host, and a third-party client can name a
    URL with a token in it. The same reasoning `ConfigurationError` already
    follows.

    **It is logged with its traceback**, because a 500 that says nothing to the
    caller *and* nothing to the operator is worse than the plain-text one it
    replaces. Stdlib logging, which `infra/observability.py` renders as JSON with
    the request's id, scrubbed, and reports to Sentry when a DSN is set.

    **The one reporting point (decision 339).** Sentry and, with
    `ANALYTICS_ERRORS_ENABLED`, PostHog get the same error with the same
    `ErrorContext`: the request id, the route template (never the raw path,
    whose ids name records) and the member's id only with analytics consent.
    A deliberate 4xx never reaches this handler, so neither tool sees one.
    """
    context = report_server_error(request, exc)
    response = problem(status_code=OPERATOR_ERROR, title="Internal Server Error")
    # Set here because this handler runs outside every middleware, where
    # `RequestIdMiddleware` cannot add it: the id a user quotes for a 500.
    if context.request_id:
        response.headers[REQUEST_ID_HEADER] = context.request_id
    return response


def report_server_error(request: Request, exc: Exception) -> ErrorContext:
    """**The one reporting point** for every 500 (decision 339): logged with
    its traceback, which Sentry captures inside `reporting(context)`, and handed
    to PostHog's reporter with the same context. `exc` never reaches a body."""
    context = ErrorContext(
        request_id=structlog.contextvars.get_contextvars().get("request_id"),
        route=route_template(request),
        member_id=member_on(request.state),
    )
    with reporting(context):
        logging.getLogger(__name__).error(
            "unhandled error serving %s %s",
            request.method,
            context.route,
            exc_info=exc,
        )
    reporter: ErrorReporter | None = getattr(request.app.state, "error_reporter", None)
    if reporter is not None:
        reporter.report(exc, context)
    return context


def route_template(request: Request) -> str:
    """The matched route's template, such as `/api/v1/sessions/{session_id}`,
    or `UNMATCHED_ROUTE`.

    **The router's prefix is on FastAPI's effective route context**, not on
    `scope["route"]`, whose `path` is the router-relative original (FastAPI
    0.137 onwards); Sentry's FastAPI integration reads it the same way.
    """
    effective = request.scope.get("fastapi", {}).get("effective_route_context")
    for path in (
        getattr(effective, "path", None),
        getattr(request.scope.get("route"), "path", None),
    ):
        if isinstance(path, str) and path:
            return path
    return UNMATCHED_ROUTE


async def handle_request_validation_error(
    request: Request,  # noqa: ARG001
    exc: Exception,
) -> JSONResponse:
    """A malformed request body, in the one shape.

    **FastAPI answers `RequestValidationError` itself, with `{"detail": [...]}`.**
    That is not Problem Details, so without this every 422 from body validation
    breaks the promise this module exists to keep — and it breaks it on the most
    ordinary failure there is, a form with a bad field.

    Nothing exposed it until writes arrived: the only 422 before this PR came
    from our own `ValidationError`, raised for a forged cursor.

    The field errors **are** returned, unlike a 500's detail. They describe the
    caller's own request, tell them nothing about this service, and without them
    a client cannot say which field was wrong.
    """
    body = getattr(exc, "body", None)
    errors = [_refused(error, body) for error in getattr(exc, "errors", lambda: [])()]
    detail = "; ".join(
        f"{'.'.join(str(part) for part in loc[1:])}: {message}" for loc, message in errors
    )
    return problem(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        title="Unprocessable Content",
        detail=detail or None,
        # **The message only, never `input`.** Pydantic's error carries the
        # submitted value; a password typed into the wrong field must not come
        # back in the response, or land in a log that records response bodies.
        errors=[{"pointer": pointer(loc), "message": message} for loc, message in errors],
    )


#: The published shape of every 422, replacing FastAPI's `{"detail": [...]}`,
#: which this service has never sent. `components.schemas` keeps FastAPI's two
#: names so every route that already refers to them now documents the truth.
VALIDATION_ERROR_SCHEMA: dict[str, Any] = {
    "title": "ValidationError",
    "type": "object",
    "required": ["pointer", "message"],
    "properties": {
        "pointer": {
            "type": "string",
            "title": "Pointer",
            "description": (
                "RFC 6901 JSON Pointer. Into the request body for a body field "
                "(`/answers/0/text`); `/<location>/<name>` for a parameter "
                "(`/query/limit`, `/path/user_id`). Empty for the body as a whole."
            ),
        },
        "message": {
            "type": "string",
            "title": "Message",
            "description": "What is wrong. Never echoes the submitted value.",
        },
    },
}
PROBLEM_422_SCHEMA: dict[str, Any] = {
    "title": "HTTPValidationError",
    "type": "object",
    "description": (
        "RFC 9457 Problem Details, as every error from this API. A 422 always "
        "carries `errors` — one entry per invalid field, or empty when the "
        "request is refused as a whole — beside the human-readable `detail`."
    ),
    "required": ["type", "title", "status", "errors"],
    "properties": {
        "type": {"type": "string", "title": "Type"},
        "title": {"type": "string", "title": "Title"},
        "status": {"type": "integer", "title": "Status"},
        "detail": {"type": "string", "title": "Detail"},
        "errors": {
            "type": "array",
            "title": "Errors",
            "items": {"$ref": "#/components/schemas/ValidationError"},
        },
    },
}


def document_problem_422(application: FastAPI) -> None:
    """Publish the real 422 shape in the OpenAPI document.

    FastAPI documents every route's 422 as `HTTPValidationError` —
    `{"detail": [{"loc", "msg", "type"}]}` — which is what *its* handler sends
    and ours replaces. The route declarations already point at those two
    component names, so rewriting the components corrects every route at once.
    """
    generate = application.openapi

    def openapi() -> dict[str, Any]:
        if application.openapi_schema:
            return application.openapi_schema
        schema = generate()
        components = schema.setdefault("components", {}).setdefault("schemas", {})
        components["ValidationError"] = VALIDATION_ERROR_SCHEMA
        components["HTTPValidationError"] = PROBLEM_422_SCHEMA
        return schema

    application.openapi = openapi  # type: ignore[method-assign]


#: The `401` a preview header can add to any route that honours it (decision 313).
PREVIEW_ENDED = (
    "`/problems/preview-ended`: the preview named by `X-EF-Preview` has ended "
    "(`end_reason`: `idle`, `max_length` or `sign_out` when this request ended "
    "it, otherwise the reason it ended with; `session_id`: which preview)."
)

#: The `404` a preview header that names no usable preview adds (decision 313).
PREVIEW_NOT_FOUND = (
    '`/problems/preview-not-found` (title "Preview not found"): `X-EF-Preview` '
    "names no preview this caller may use: previews are off, the caller lacks the "
    "preview permission, the id is malformed, or it names no preview of this admin. "
    'Every case gets the same answer, so it never tells "not an admin" from '
    '"no such preview".'
)

#: The `403` every write answers in a preview, and a read refused there too.
#: The `401` every signed-in route documents: one statement of it (rule 8),
#: read by every route module that declares it.
UNAUTHORISED: dict[int | str, dict[str, Any]] = {
    status.HTTP_401_UNAUTHORIZED: {
        "description": "The bearer token is absent, malformed, expired or wrongly signed."
    }
}


READ_ONLY_VIEW_AS = (
    "`/problems/read-only-view-as` (`code: read_only_view_as`): sent with "
    "`X-EF-Preview`, an admin's preview of a user is read only."
)


def _described[Code: (str, int | str)](
    responses: dict[Code, dict[str, Any]], code: Code, text: str
) -> None:
    """Document `text` under `code`, beside any description it already has."""
    held = responses.get(code, {}).get("description")
    described = f"{held}\n\n{text}" if held else text
    responses[code] = {**responses.get(code, {}), "description": described}


def document_preview(
    application: FastAPI, *, header: str, read_only_methods: frozenset[str]
) -> None:
    """Publish the preview's refusals on every operation that honours ``header``.

    Keyed on the header parameter itself, which the one dependency resolving a
    caller declares, so the documented set is exactly the honouring set: a
    `401` and a `404` on each, and a `403` on each method a preview may not use. A read
    refused in a preview documents its own `403` (`READ_ONLY_VIEW_AS`).
    """
    generate = application.openapi

    def openapi() -> dict[str, Any]:
        if application.openapi_schema:
            return application.openapi_schema
        schema = generate()
        for operations in schema.get("paths", {}).values():
            for method, operation in operations.items():
                parameters = operation.get("parameters", [])
                if not any(p.get("in") == "header" and p.get("name") == header for p in parameters):
                    continue
                responses = operation.setdefault("responses", {})
                _described(responses, "401", PREVIEW_ENDED)
                _described(responses, "404", PREVIEW_NOT_FOUND)
                if method.upper() not in read_only_methods:
                    _described(responses, "403", READ_ONLY_VIEW_AS)
        return schema

    application.openapi = openapi  # type: ignore[method-assign]


def register(application: FastAPI) -> None:
    """Attach the handlers.

    Order matters: the `AppError` handler is registered first so a deliberate
    error keeps its own status, and the catch-all only sees what nothing else
    claimed. Starlette dispatches on the most specific registered class.
    """
    application.add_exception_handler(AppError, handle_app_error)
    # FastAPI installs its own handler for this one, so ours has to replace it
    # explicitly — the catch-all below never sees it.
    application.add_exception_handler(RequestValidationError, handle_request_validation_error)
    application.add_exception_handler(Exception, handle_unexpected_error)
