"""The base error taxonomy.

Transport-agnostic on purpose: no HTTP status codes here. The API layer maps
these to responses, which is what keeps ``domain/`` free of framework concepts.
"""

from typing import ClassVar


class AppError(Exception):
    """Base class for every error this application raises deliberately."""

    def problem_members(self) -> dict[str, object]:
        """Extension members for the problem document — RFC 9457 lets a problem
        type carry its own. None by default; a refusal that has facts a client
        acts on overrides this (settled decision #197)."""
        return {}

    def problem_headers(self) -> dict[str, str]:
        """Response headers the refusal carries. None by default; a rate limit
        sets `Retry-After`."""
        return {}

    def problem_title(self) -> str | None:
        """The problem document's `title`, when a problem type fixes one; the
        class name otherwise (``None``)."""
        return None


class NotFoundError(AppError):
    """The resource does not exist, or is not visible to this caller.

    Deliberately conflates the two. Distinguishing them leaks the existence of
    other tenants' rows to anyone who can enumerate ids.
    """


# One detail per resource for a `NotFoundError`, raised from every layer; a
# wording typed out anywhere else fails `tests/unit/test_errors.py`.
NO_SUCH_MENTOR = "no such mentor"
NO_SUCH_SESSION = "no such session"
NO_SUCH_SESSION_TYPE = "no such session type"
NO_SUCH_REVIEW_OF_YOURS = "no such review of yours"
NO_MENTOR_PROFILE = "this user has no mentor profile"
NO_LINKED_ACCOUNT = "no account is linked to this identity"
NO_SUCH_USER = "no such user"
NO_SUCH_FILE = "no such file"
NO_SUCH_BOOKABLE_SESSION_TYPE = "no such bookable session type"
NO_SUCH_INVITE = "no such invite"
NO_GOAL = "this user has no goal"
NO_SUCH_AWARD = "no such award"
NO_SUCH_EDUCATION_ENTRY = "no such education entry"
NO_SUCH_WINDOW = "no such window"
NO_SUCH_QUESTION = "no such question"
NO_SUCH_AVAILABILITY_RULE = "no such availability rule"


class PreviewUserNotFoundError(NotFoundError):
    """No user an admin may preview matches: unknown, deleted, an admin, or the
    admin themselves (decision 309). Typed so the picker can say so."""


class PreviewNotFoundError(NotFoundError):
    """`X-EF-Preview` names no preview this caller may use (decision 313):
    previews off, no PREVIEW permission, a malformed id, or no preview of this
    admin. One message and one type for all, so no case is told from another."""

    def __init__(self) -> None:
        super().__init__("no such preview")

    def problem_title(self) -> str | None:
        return "Preview not found"


class ConflictError(AppError):
    """The request cannot be applied to the current state of the resource."""


class MissedReasonAlreadySentError(ConflictError):
    """The caller already said why they missed this session; one each."""


class ForbiddenError(AppError):
    """The caller may see this resource but may not take this action on it.

    Only where the caller already knows the row exists, such as a party to a
    session, so the refusal discloses nothing. Anywhere else a refusal is
    :class:`NotFoundError`.
    """


class ReadOnlyViewAsError(ForbiddenError):
    """A write, or a read that hands out the means to write, in an admin's
    preview of a user (decision 313): previews are read only."""

    def problem_members(self) -> dict[str, object]:
        return {"code": "read_only_view_as"}

    def problem_title(self) -> str | None:
        return "Read only"


class MissedReasonNotYoursError(ForbiddenError):
    """The other party missed this session and the caller did not, so the
    caller has nothing to explain."""


class ReminderMenteeOnlyError(ForbiddenError):
    """Only the mentee who made a request may remind the mentor about it
    (decision 294); the caller is the mentor."""


class NotConnectedError(ForbiddenError):
    """The caller may message only people they have booked with (M0, ADR
    0010). The same answer for a stranger, nobody, and the caller themselves,
    so it discloses nothing about who exists."""


class RecipientPausedError(ConflictError):
    """The other person is a paused mentor: the chat is read only until they
    resume (decision 301)."""


class RecipientClosedError(ConflictError):
    """The other person closed their account: the chat is read only for good
    (decision 301)."""


class RequestNotPendingError(ConflictError):
    """The request no longer awaits the mentor's answer: answered, withdrawn,
    expired, or past its deadline. There is nothing to remind them about."""


class WrapLetterSealedError(ConflictError):
    """The mentor sealed their wrap letter, so its goals no longer change."""


class ReminderAlreadySentError(ConflictError):
    """The mentee already reminded the mentor about this request; once each."""


class LinkPlatformTakenError(ConflictError):
    """The caller already has a link on this platform; one each, except
    websites (decision 275). Edit or delete the one they have."""


class LimitReachedError(ConflictError):
    """A count has reached its limit; `limit` says how many, as the problem's
    `limit` member, so the client need not repeat the number. Subclassed once
    per problem type, never raised itself."""

    def __init__(self, message: str = "", *, limit: int) -> None:
        super().__init__(message)
        self.limit = limit

    def problem_members(self) -> dict[str, object]:
        return {"limit": self.limit}


class WebsiteLimitReachedError(LimitReachedError):
    """The caller already lists the most websites allowed (decision 275)."""


class SessionTypeLimitReachedError(LimitReachedError):
    """The mentor already holds as many session types as they may (Session
    Types PRD, decision 286): the default, or a support override."""


class AccountExistsError(ConflictError):
    """A first sign-in's email already belongs to an account it is not linked to.

    Refused rather than linked, and refused rather than duplicated. Linking by
    email is how an account is taken over; a second account for one address is
    how a person ends up with two histories. The only safe outcome is a person —
    support — deciding (settled decision #178).

    Carries a problem type, because the client's response is unlike any other
    refusal: not "sign in again", but "contact support".
    """


class InviteForNewAccountsError(ConflictError):
    """The caller's account is too old to claim an invite (decision 264).

    Carries a problem type: the client says "invites are for new accounts"
    rather than a generic conflict, and nothing the caller does with the code
    changes the answer.
    """


class InsufficientCreditError(ConflictError):
    """The caller has no spendable credit left.

    A conflict rather than a validation failure: the request is well formed and
    the offering is real — what is wrong is the caller's balance, which is state.

    Carries a problem type, because the client's response is unlike every other
    refusal on the booking path: not "pick another time", but "you are out of
    credits", which is a different screen. Settled decision #110's bar for
    earning one.
    """


class MissingItemsError(ConflictError):
    """A refusal that names what the caller still owes, as the `missing`
    extension member: plain strings, because `core` imports nothing."""

    def __init__(self, message: str = "", *, missing: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.missing = missing

    def problem_members(self) -> dict[str, object]:
        return {"missing": list(self.missing)}


class OnboardingIncompleteError(MissingItemsError):
    """The profile does not yet meet the bar for finishing onboarding.

    A conflict rather than a validation failure: nothing about the *request* is
    wrong, and the caller sent no body at all. What is wrong is the state of the
    resource, which is exactly what 409 says.

    Carries a problem type, because the client's response differs from every
    other refusal on this route — send the user back to the profile form, never
    retry. That is the bar settled decision #110 set for earning one.

    `missing` names the mentee requirements still owed, in step order, sent as
    the `missing` extension member (decision 261). Plain strings, because
    `core` imports nothing: the caller passes the domain's codes.
    """


class MentorApplicationIncompleteError(MissingItemsError):
    """A mentor application cannot be submitted while it is missing something.

    Its own problem type for the same reason as onboarding's: the client sends
    the mentor back to the step that is missing, never retries. `missing`
    carries the domain's `MentorApplicationItem` codes, in step order.
    """


class MentorApplicationDeclinedError(ConflictError):
    """A declined mentor's booking setup is locked (owner, 2026-10-20).

    Session types, hours, the calendar, conferencing and the booking rules can
    be read but not changed; the profile stays editable. `fields` names the
    booking rules a mentor-profile write sent, and is empty elsewhere.
    """

    def __init__(self, message: str = "", *, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.fields = fields

    def problem_members(self) -> dict[str, object]:
        return {"fields": list(self.fields)}


class MentorPausedThemselvesError(ConflictError):
    """An admin tried to relist a mentor who paused themselves: only the mentor
    resumes their own pause (decision 75; Admin PRD, 2026-10-26)."""


class MentorApplicationDecidedError(ConflictError):
    """The application was already approved or declined, so there is nothing to
    submit. A type of its own: the client shows the outcome, not the form."""


class MentorApplicationNotSubmittedError(ConflictError):
    """An admin decided on an application the mentor never submitted (#660).
    An admin decides on what was submitted, never on a draft."""


class BookingNeedsOnboardingError(MissingItemsError):
    """Booking is for someone who has finished onboarding (owner, 2026-10-18).

    Its own problem type: the client shows the finish-setup step, then brings
    the mentee back to confirm. `missing` names the mentee answers still owed,
    as on `/problems/onboarding-incomplete`; it can be empty when every answer
    is given and only the completion call is left.
    """


class AlreadyReviewedError(ConflictError):
    """This session already carries a review by this author.

    Terminal: no amount of waiting makes it succeed. Separate from
    :class:`ReviewIntervalError` because a client's response to the two differs,
    which is precisely the condition settled decision #110 named as the trigger
    for a machine-readable problem type.
    """


class ReviewIntervalError(ConflictError):
    """This author reviewed the same offering inside ``REVIEW_INTERVAL``.

    Retryable, once the window passes — the opposite of the error above, and
    indistinguishable from it without a type.
    """


class BookingOverlapError(ConflictError):
    """The mentee already has a live session at an overlapping time (#342).

    Each of the three booking limits carries its own problem type, because the
    client's copy differs for each and none of them should suggest cancelling.
    """


class BookingWithMentorExistsError(ConflictError):
    """The mentee already has a live session with this mentor (#342)."""


class JoinWindowClosedError(ConflictError):
    """Arrivals have stopped and this party never pressed Join in time, so the
    door is closed to them (owner, 2026-10-08)."""


class NoEntryTroubleError(ConflictError):
    """Neither party is stuck getting into this session's Daily room, or it is
    not a Daily session, so it is not moved to Google Meet (decision 392)."""


class NoMeetFallbackError(ConflictError):
    """The session has no calendar event to add a Google Meet to (decision 392)."""


class RoomNotOpenError(ConflictError):
    """The session's room is not open now: before the door opens or after it
    shuts (decision 393 names what was a plain conflict)."""


class NotDailyError(ConflictError):
    """The session is not an EduFurther video (Daily) call, so there is no
    token to hand out; its own way in is `/door` (decision 393)."""


class BookingLimitReachedError(LimitReachedError):
    """The mentee already holds the most live sessions allowed at once (#342)."""


class PendingUploadLimitReachedError(LimitReachedError):
    """The person already holds the most uploads nothing uses yet: intake files
    no booking answers, or message files not yet sent (#281, decision 302)."""


class MoveTooLateError(ConflictError):
    """A confirmed session is inside the mentee's refund window, so it can no
    longer be moved, only cancelled (decision 300)."""


def retry_after(seconds: int) -> dict[str, str]:
    """The `Retry-After` header a refusal that resolves with time carries."""
    return {"Retry-After": str(seconds)}


class RateLimitedError(AppError):
    """The caller has done this too often recently (#281).

    Carries when to try again, which the API layer sends as `Retry-After`. Not a
    `ConflictError`: nothing about the resource is in the way, only time is.
    """

    def __init__(self, message: str = "", *, retry_after_seconds: int) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds

    def problem_headers(self) -> dict[str, str]:
        return retry_after(self.retry_after_seconds)


class ValidationError(AppError):
    """Input violated a domain rule, as opposed to failing a schema check.

    `field_errors` names the parts of the request at fault as `(pointer,
    message)` pairs — RFC 6901 pointers into the body, the shape the 422's
    `errors` member publishes (#195). Empty for a refusal about the request as
    a whole, which is most of them.
    """

    def __init__(self, message: str = "", *, field_errors: tuple[tuple[str, str], ...] = ()):
        super().__init__(message)
        self.field_errors = field_errors

    def problem_errors(self) -> list[dict[str, str]]:
        """The 422's `errors`: a pointer and a message each (#195). A problem
        type may add members to each entry, never take these away."""
        return [{"pointer": field, "message": message} for field, message in self.field_errors]


class AnalyticsWindowError(ValidationError):
    """An admin Analytics request asked for a window that cannot be read: a
    bad preset, half a range, a day before the earliest or after today
    (decision 324), or a breakdown its funnel does not offer (decision 331)."""


class FileTooLargeError(ValidationError):
    """An uploaded file is over the configured size limit (intake and message
    files alike, decision 302)."""


class FileTypeNotAllowedError(ValidationError):
    """An uploaded file is not a PDF or a Word `.docx`, judged from its bytes:
    any other type, a macro-enabled document, a renamed zip or a zip bomb."""


class FileUnavailableError(ValidationError):
    """A message's `file_id` is not the sender's own unsent upload: somebody
    else's, already sent, or swept (decision 302)."""


class SessionNotMissedError(ValidationError):
    """Nobody is recorded as missing this session: it is not settled
    (`completed` or `no_show`) yet, or it is and neither party's attendance
    is recorded as `no_show`."""


class ConfigurationError(AppError):
    """A required setting is absent or unusable, found when something needs it.

    Distinct from the others: this is an operator fault, not a caller fault, and
    it must never be mapped to a 4xx. Raised where the setting is consumed rather
    than at startup, because settings load before a database is necessarily
    reachable and a required field would break ``import app.main``.
    """


class UpstreamError(AppError):
    """A third party we depend on failed, or answered in a way we cannot use.

    **Here rather than beside the adapters that raise it**, for the reason
    `AuthenticationError` gives below: `api` may not import `infra`, so an error
    defined there is one the transport layer cannot map. Left in `infra` it fell
    through to a 500 — an unmapped `AppError`, exactly the gap that table's
    fallback exists to make visible.

    Not the caller's fault, so never a 4xx. The one case where the caller can
    act — a Google grant that came back without a refresh token — is still a
    fault of the exchange rather than of the request that started it.
    """


class AuthenticationError(AppError):
    """The caller could not be authenticated.

    Lives here rather than beside the token verifier that raises it. ``api`` may
    not import ``infra``, so an error defined there is an error the transport
    layer cannot map — it fell through to a 500 exactly once, which is how this
    ended up in the taxonomy where it belonged all along.

    One error for every cause. A caller learning *which* check failed learns
    which half of their guess was right.
    """


class PreviewEndedError(AuthenticationError):
    """The admin's preview named by `X-EF-Preview` has ended (decision 313):
    `end_reason` says why and `session_id` which, so the client returns to the
    admin's own view. Unlike every other `401`, it names its cause, because
    the header, not the token, is what stopped working."""

    def __init__(self, *, end_reason: str, session_id: str) -> None:
        super().__init__("this preview has ended")
        self.end_reason = end_reason
        self.session_id = session_id

    def problem_members(self) -> dict[str, object]:
        return {"end_reason": self.end_reason, "session_id": self.session_id}


class ServiceUnavailableError(AppError):
    """A feature of this service cannot answer right now: switched off or
    unconfigured here, or a source it reads is out of reach. Always a `503`,
    never `UpstreamError`'s `502`: the state is this service's own, and the
    client may try again later. Subclassed once per problem type, never raised
    itself."""

    #: Seconds the client is told to wait, sent as `Retry-After`. ``None`` where
    #: waiting would not help, such as a feature not set up here.
    RETRY_AFTER_SECONDS: ClassVar[int | None] = None

    def problem_headers(self) -> dict[str, str]:
        wait = self.RETRY_AFTER_SECONDS
        return {} if wait is None else retry_after(wait)


class DatabaseBusyError(ServiceUnavailableError):
    """Every database connection this service may hold is in use, and none came
    free in time (ADR 0005)."""

    #: A connection frees up as soon as another request finishes.
    RETRY_AFTER_SECONDS = 5


class WritingAssistUnavailableError(ServiceUnavailableError):
    """The writing assistant has no answer to give right now (decision 267).

    Off, unconfigured, the router unreachable or out of time, or an answer the
    router itself would not stand behind: the client's response is the same
    for every one ("couldn't write that now, try again or write your own"), so
    one class and one problem type. A `503`, not `UpstreamError`'s `502`: the
    feature being switched off is this service's own state (decision 142's
    reopen case), and the client is meant to try again later.
    """


class AnalyticsUpstreamError(ServiceUnavailableError):
    """The product-analytics source cannot answer: not configured here, out of
    reach, out of time, or an answer we cannot read (decision 331).

    A `503` with `Retry-After`, like the writing assistant's: unconfigured is
    this service's own state, and the admin page says to try again in a few
    minutes. The cause is logged, never sent.
    """

    #: How long the page is told to wait before asking again.
    RETRY_AFTER_SECONDS = 60


class PushUnavailableError(ServiceUnavailableError):
    """Web Push is not configured here (#386, decision 312).

    A `503` for the same reason as the writing assistant's: it is this
    service's own state, and the client is to hide the opt-in rather than
    retry.
    """


class VideoAlreadyReceivedError(ConflictError):
    """A thank-you invite's clip was already received or reviewed, so its link
    takes no new upload (decision 372)."""


class VideoNotReviewableError(ConflictError):
    """A thank-you invite has no clip to approve or reject: none received yet,
    or withdrawn (decision 372)."""


class VideoUploadUnavailableError(ServiceUnavailableError):
    """No video host is configured here, so no upload can start (decision 372).
    A `503`: this service's own state, as push's is."""


class RemindersUnavailableError(ServiceUnavailableError):
    """No marketing provider is configured here, so no thank-you reminder can
    start (decision 372). A `503`: this service's own state, as uploads' is."""


class EmailNotFoundError(NotFoundError):
    """No registered email has this key, or it has no such variant (PRD 28)."""


class EmailNotSetUpError(AppError):
    """The email's template is not the shared one, so its lines are read only
    and a save is refused (PRD 28, 423)."""


class EmailLineConflictError(ConflictError):
    """Another admin saved this email's line since it was read, so nothing was
    written (PRD 28). Names who saved and when, for the editor's bar."""

    def __init__(self, *, updated_by_name: str, updated_at: str) -> None:
        super().__init__("another admin saved this email first")
        self.updated_by_name = updated_by_name
        self.updated_at = updated_at

    def problem_members(self) -> dict[str, object]:
        return {"updated_by_name": self.updated_by_name, "updated_at": self.updated_at}


class EmailLineInvalidError(ValidationError):
    """A line breaks a rule (PRD 28). Each entry adds the line, a code the
    editor maps to its copy, and the value and suggestion it is about."""

    def __init__(self, entries: tuple[dict[str, str], ...]) -> None:
        super().__init__("a line breaks a rule")
        self.entries = entries

    def problem_errors(self) -> list[dict[str, str]]:
        return [dict(entry) for entry in self.entries]
