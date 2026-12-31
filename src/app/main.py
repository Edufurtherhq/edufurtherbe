"""Application composition root.

Exempt from the layer check: this is the one place allowed to see everything.
"""

import datetime as dt
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from app.api import errors
from app.api.deps.core import (
    PREVIEW_HEADER,
    READ_ONLY_METHODS,
    close_engines,
    get_session_factory,
)
from app.api.deps.public_pages import KeptPages
from app.api.deps.sessions import session_follow_ups
from app.api.deps.site import (
    SITE_READS_PER_MINUTE,
    SITE_REQUEST_KEYS,
    SITE_REQUESTS_PER_DAY,
    SITE_REQUESTS_PER_HOUR,
    SITE_REQUESTS_TOGETHER_PER_HOUR,
)
from app.api.edge_proxy import EdgeProxyMiddleware
from app.api.limits import BodyLimitMiddleware
from app.api.per_viewer import PerViewerHeadersMiddleware
from app.api.request_id import HEADER as REQUEST_ID_HEADER
from app.api.request_id import RequestIdMiddleware
from app.api.routes import (
    admin,
    admin_analytics,
    admin_credits,
    admin_emails,
    admin_mentors,
    admin_preview,
    admin_sessions,
    admin_thank_you_videos,
    admin_users,
    availability,
    callbacks,
    catalogue,
    featured,
    health,
    intake_files,
    internal_jobs,
    invites,
    me_attribution,
    me_calendar,
    me_conferencing,
    me_intake,
    me_interest,
    me_links,
    me_mentee_stats,
    me_mentor_application,
    me_mentor_matches,
    me_mentor_stats,
    me_mentors,
    me_messages,
    me_notices,
    me_onboarding,
    me_referrals,
    me_reviews,
    me_session_types,
    me_thank_you,
    me_writing_assist,
    mentor_schools,
    mentors,
    message_files,
    push,
    reviews,
    session_call,
    session_types,
    sessions,
    site,
    slots,
    thank_you_videos,
    user_attributes,
    users,
    wraps,
)
from app.api.routes.sessions import REPLAYED_HEADER
from app.core.config import (
    Settings,
    analytics_gaps,
    env_key,
    get_settings,
    member_sync_gaps,
    production_gaps,
)
from app.core.errors import ConfigurationError
from app.core.wiring import wired
from app.domain.attendance import (
    CALL_PAGE_KEYS,
    CALL_PAGE_REQUESTS_PER_WINDOW,
    CALL_PAGE_WINDOW_SECONDS,
)
from app.domain.rate_limits import KeyedSlidingWindows, SlidingWindow
from app.domain.thank_you_videos import (
    UPLOAD_WINDOW_KEYS,
    UPLOAD_WINDOW_SECONDS,
    UPLOADS_PER_INVITE,
)
from app.infra.clients.ai_router import load_signing_key
from app.infra.clients.emailit_audiences import audiences_for, sending
from app.infra.clients.notifications import email_bcc_gaps, live_notifier, site_requests_gaps
from app.infra.clients.posthog_errors import SHUTDOWN_DEADLINE, error_reporter_for
from app.infra.clients.video_host import video_host_for
from app.infra.clients.web_push import sender_for
from app.infra.db.engine import NoConnectionFree
from app.infra.db.outbox import collect_queued, stop_collecting
from app.infra.db.outbox_delivery import deliver
from app.infra.db.session_writer import set_up_session
from app.infra.observability import configure_logging, configure_sentry

#: Routes called by machines, never through the front end's proxy, so the
#: origin lock passes them: each checks a signature or a sealed state itself.
#: Google's OAuth redirect (`me_calendar.callback_router`) shares the callbacks
#: prefix, so it is exempt by the first entry. A full pool answers them without
#: `Retry-After` (`errors.database_busy_handler`).
MACHINE_ROUTES = (callbacks.router.prefix, internal_jobs.router.prefix)

# Tag metadata, so /docs explains each group rather than listing bare paths.
# A reader arriving at the schema cold should learn what a group is for and what
# it deliberately is not, without opening a route module.
OPENAPI_TAGS: list[dict[str, str]] = [
    {
        "name": "internal-jobs",
        "description": (
            "Machine-only QStash deliveries for recurring application work. "
            "There is no Supabase user token: the raw body, issuer, time window, "
            "and exact configured destination are verified before parsing."
        ),
    },
    {
        "name": "health",
        "description": (
            "`/health` is liveness and touches no dependency: a check that fails "
            "when the database is slow causes a restart of a process that was "
            "fine. `/ready` is readiness: `503` when the database does not answer "
            "within two seconds, the path for a deploy healthcheck."
        ),
    },
    {
        "name": "reviews",
        "description": (
            "What a mentee says about a session, and what may be said next.\n\n"
            "**One review per session, appended and never overwritten.** A "
            "mentor's profile is a dated list, which shows a trajectory under "
            "append and silently rewrites history under edit, so a ten-minute "
            "correction window exists and an amendment does not.\n\n"
            "The four mentor questions are a three-point scale published as "
            "words, not numbers: `poor`, `okay`, `great`."
        ),
    },
    {
        "name": "admin",
        "description": (
            "The review surface. **The only endpoints that show one user another "
            "user's records by design** — the control is the caller's grant "
            "rather than a row scope.\n\n"
            "A caller without a grant receives 404, never 403: a 403 would "
            "confirm the endpoint exists and that somebody may use it.\n\n"
            "Grants are role-specific. `mentor_approval` decides applications "
            "and does not curate the catalogue; `limited_access` may read both "
            "queues and change nothing; `super_admin` may do everything."
        ),
    },
    {
        "name": "public",
        "description": (
            "What a stranger may read about a mentor, with no token at all: "
            "the profile a mentee is choosing from, the offerings they may "
            "book, and the slots those offerings are free in.\n\n"
            "**Two things must both be true for any of it to answer** — the "
            "mentor is `approved` *and* `listed`. The pair is not redundant: "
            "approval and listing are written by separate events so that one "
            "event states one fact, and no constraint ties them, so a `pending` "
            "mentor who is `listed` is a legal row. Gating on listing alone "
            "would publish an unvetted mentor's calendar to anyone who asked."
            "\n\n"
            "Every refusal here is `404`, whatever the reason — no such mentor, "
            "not approved, not listed, offering switched off, offering deleted. "
            "Telling them apart tells anyone who can guess an id which mentors "
            "exist and what state they are in.\n\n"
            "Separate from `catalog`, which is reference data the world owns; "
            "this is data about people who chose to be visible."
        ),
    },
    {
        "name": "availability",
        "description": (
            "What a mentor declares they are free for — **not** what a mentee "
            "can book. Weekly rules and dated exceptions, owned and edited by "
            "the mentor.\n\n"
            "The bookable answer is `GET /users/{id}/availability/slots`, "
            "which takes no token and sits under `public`: it reads these "
            "rules, swaps in the offering's own scheduling windows where it has "
            "any, subtracts exceptions and existing sessions, applies the "
            "notice window, and returns instants. A client computing slots from "
            "the rules directly would be reimplementing that, and would drift "
            "from it.\n\n"
            "Overlapping windows on one day are refused with `409` by an "
            "exclusion constraint rather than by a check before the write — "
            "checking then writing is the race the constraint exists to close."
        ),
    },
    {
        "name": "sessions",
        "description": (
            "A booking, from the moment it is claimed through whatever it "
            "becomes. Reading is scoped to the two parties; writing is booking "
            "and the four transitions.\n\n"
            "**`starts_at` must be an instant `/slots` currently offers**, to "
            "the second. This surface asks that endpoint rather than "
            "reimplementing it, so everything deciding availability applies "
            "here with no second set of rules to disagree with — and every "
            "reason an instant is unavailable is one `422`, because the "
            "client's answer to all of them is to re-read the slots.\n\n"
            "**`Idempotency-Key` is required on booking.** A retry replays the "
            "original response rather than booking a second hour.\n\n"
            "Who may take an action is part of the action: a mentee has no "
            "accept, a mentor has no withdraw, and either party may cancel a "
            "confirmed session. Asking for one that is not yours gets `404` — "
            "the action's URL does not exist for you — where being the right "
            "party in the wrong state gets `409` naming the state."
        ),
    },
    {
        "name": "intake-files",
        "description": (
            "Files a mentee uploads to answer an offering's `file_upload` "
            "questions: upload first for a `file_id`, answer with it on "
            "`POST /sessions`, download through the API. PDF and Word only, "
            "private, and readable by the uploader, the session's mentor and "
            "admins alone."
        ),
    },
    {
        "name": "session-types",
        "description": (
            "A mentor's own offerings and the intake form each one asks — the "
            "management surface, not the shop window.\n\n"
            "**Its own tag rather than `users`**, which it shared until the "
            "surface grew past a single list. Settled decision #64 gives "
            "everything outside the catalogue *its domain name*, and this is a "
            "domain: creating, editing and retiring what a mentor sells, plus "
            "the questions a mentee answers when booking it.\n\n"
            "**Not the same answer as `GET /users/{id}/session-types`**, which "
            "is public and shows only what a mentee may book. An offering you "
            "have switched off is absent there and present here, and while your "
            "profile is unlisted that endpoint answers `404` for you as well as "
            "for everybody else."
        ),
    },
    {
        "name": "review-moderation",
        "description": (
            "Reviews written about you, and asking somebody to look at one.\n\n"
            "**Reporting hides nothing, and that is the design.** A mentor who "
            "could remove reviews they dislike would make the rating meaningless "
            "and mislead every mentee reading the profile — which is what the "
            "review system exists to prevent. The subject reports; an admin "
            "decides; only an upheld report removes anything.\n\n"
            "The review stays visible while a report is pending. Hiding on "
            "report is the same power under another name, exercised one "
            "complaint at a time.\n\n"
            "**Separate from `reviews`**, which is the *author's* surface "
            "— writing one, correcting a typo inside ten minutes, and finding "
            "sessions still owed. The two have opposite ideas of whose text is "
            "whose, and settled decision #64 gives a domain its own name."
        ),
    },
    {
        "name": "messages",
        "description": (
            "Chats between a mentor and a mentee: one chat per pair, open while "
            "the two have a booked session between them (confirmed, completed, "
            "missed or canceled). Keyed by the other person's user id. A paused "
            "mentor or a closed account makes a chat read only (ADR 0010)."
        ),
    },
    {
        "name": "analytics",
        "description": (
            "Where the caller's account came from (recorded once, after the "
            "first sign-in) and their answer to analytics cookies (PRD 30)."
        ),
    },
    {
        "name": "referrals",
        "description": (
            "Inviting somebody, and the recurring grant one qualifying invite "
            "opens.\n\n"
            "**The gate is the point, not the invite.** A qualifying invite pays "
            "two credits once — but what it really does is open the monthly "
            "grant, which arrives every month thereafter. That asymmetry is why "
            "the bar is the invitee *finishing their profile* rather than "
            "signing up: somebody who signs up and vanishes unlocks nothing, "
            "and without that separation ten throwaway addresses farm a "
            "recurring benefit forever.\n\n"
            "Uniqueness is scoped to the referrer and the address, not the "
            "address alone — two people may invite the same person, and "
            "refusing the second would make this a race to invite.\n\n"
            "**No invite UI exists yet.** These endpoints are reachable and "
            "correct; the screens have not caught up."
        ),
    },
    {
        "name": "onboarding",
        "description": (
            "Finishing onboarding, and the starter credit that goes with it.\n\n"
            "**Its own tag rather than `users`**, per settled decision #64: this "
            "is a transition in a user's lifecycle that pays a credit, not a "
            "field on their record.\n\n"
            "Credit is earned for **finishing a profile**, never for "
            "signing up — signing up is free and finishing one is work, which is "
            "the whole of the anti-farming property. Completion is therefore "
            "refused with `409` and the problem type "
            "`/problems/onboarding-incomplete` until the caller has a profile "
            "and a finished role beside it: a mentor profile, or a mentee goal "
            "with every answer given (a help area, an origin country, a degree "
            "goal and a field of study). The problem's `missing` member names "
            "what is owed, as `GET /api/v1/me` → `onboarding` does.\n\n"
            "Finishing is credit level 1: a mentee's month is topped up to their "
            "level at once, and every month after it pays the level again, "
            "expiring at the month end. It appears under `credits` on "
            "`GET /api/v1/me`."
        ),
    },
    {
        "name": "mentor-application",
        "description": (
            "Applying to mentor. **Saving a mentor profile is not applying**: "
            "admins are told only when the mentor submits a complete "
            "application, once. What a complete application holds is listed by "
            "the `missing` member of `/problems/mentor-application-incomplete`, "
            "in step order."
        ),
    },
    {
        "name": "callbacks",
        "description": (
            "Endpoints a machine or a redirected browser lands on. **There is "
            "no bearer token on a request here, by design rather than by "
            "mistake**, which is why they are grouped apart: one of these "
            "sitting among the authenticated routes is how somebody later "
            "assumes a caller is present.\n\n"
            "Each carries its own proof instead. A scheduler signs its "
            "callbacks; an OAuth redirect carries a sealed, short-lived "
            "`state` naming the user who started the flow. Neither is a "
            "credential the caller chose, and both are refused when absent.\n\n"
            "Every callback re-reads the state it is about before acting, so "
            "one that arrives for something already settled does nothing and "
            "says so. That is what lets work be scheduled ahead without "
            "anything ever having to cancel it, and it is what makes these "
            "safe to call twice — the schedulers that drive them retry by "
            "design."
        ),
    },
    {
        "name": "thank-you-videos",
        "description": (
            "A mentee's thank-you video for their mentor (decision 372), from "
            "the invite link in an email. **No bearer token: the link's token is "
            "the credential**, and every link that opens nothing is one `404` "
            "with one body. The clip goes straight from the browser to the video "
            "host; the host's webhook (`/callbacks/mux`) says when it is in. "
            "A mentor watches theirs, signed in, at `/me/thank-you` (decision 373)."
        ),
    },
    {
        "name": "wraps",
        "description": (
            "A mentor's year-end wrap letter (decision 379): their year's figures, "
            "counted live, in the team's words, played scene by scene, then kept, "
            "shared or sealed; and the Platform wrap, the platform's own year, in the "
            "app and on a public link. Letters are switched off by "
            "`MENTOR_WRAP_ENABLED` and the Platform wrap by `PLATFORM_WRAP_ENABLED`; "
            "off, that wrap's routes are `404` and `/current` lists none of its "
            "editions. A letter or page the caller cannot see is `404` too, "
            "whatever the reason."
        ),
    },
    {
        "name": "catalog",
        "description": (
            "Public reference data, readable without a token: the mirrored "
            "university catalogue (ADR 0020), the lookup lists a profile form "
            "is built from, and the field-of-study suggestions onboarding "
            "offers. Unauthenticated because school selection happens "
            "during signup, before an account exists.\n\n"
            "**Reading is public; adding is not.** A school the catalogue does "
            "not hold is created on the authenticated education write, in the "
            "same transaction, with `created_by` set to the caller.\n\n"
            "Results exclude entries awaiting review and ones merged into "
            "another, so an institution somebody typed yesterday is not offered "
            "to everybody else until an admin has seen it."
        ),
    },
    {
        "name": "writing-assist",
        "description": (
            "Suggest a bio, drafted from your saved profile or improved from text "
            "you send, through the EduFurther AI Router. **Nothing is saved**: "
            "keep a suggestion by saving it as `about_me` with "
            "`about_me_drafted: true`. Off unless this deployment turns it on."
        ),
    },
    {
        "name": "interest",
        "description": (
            "Asking to be told when something ships, and reading back what you "
            "have asked for. Any signed-in account — a mentee waiting for "
            "mentors to appear is as much the point as a mentor waiting for "
            "payouts.\n\n"
            "**The vocabulary is open.** `feature` is a bounded slug rather than "
            "an enum, so a new coming-soon control anywhere in the product works "
            "with no release here. The cost is accepted deliberately: a "
            "misspelled key is recorded and nobody is ever notified against it, "
            "so send the spelling the rest of the product uses.\n\n"
            "**Recording is feature-agnostic; notifying is not.** Sending "
            "anything for a key needs a template and a notification member "
            "built here, every time. So a control built on this may promise "
            "*we'll let you know* and must never promise when — and nothing "
            "here is a queue anybody is working through."
        ),
    },
    {
        "name": "push",
        "description": (
            "Web Push: the server's public key, and subscribing, unsubscribing "
            "and checking this browser. One row per browser; whoever signed in "
            "there last is the one it notifies."
        ),
    },
    {
        "name": "links",
        "description": (
            "Your own links: X, YouTube, Instagram, Facebook, TikTok and up to "
            "three websites, each stored in one canonical `https://` form. "
            "LinkedIn stays `social_linkedin` on the profile."
        ),
    },
    {
        "name": "mentee-stats",
        "description": (
            "A mentee's own home figures: sessions, mentors and minutes all "
            "time, recent misses, and this month beside last. Derived per "
            "request by the rules `/me/mentor-stats` uses, from the other side."
        ),
    },
    {
        "name": "mentor-stats",
        "description": (
            "A mentor's own dashboard figures over a window, beside the equal "
            "window before it. Derived per request by the rules the public "
            "profile's figures use, and only ever about the caller."
        ),
    },
    {
        "name": "mentor-matches",
        "description": (
            "A signed-in mentee's best mentor matches, ranked against their own "
            "onboarding answers, with the reasons each matched. Only mentors "
            "who can be booked now, and only ever about the caller."
        ),
    },
    {
        "name": "my-mentors",
        "description": (
            "The mentors a mentee has met: each one they have had a completed "
            "session with, and whether they can book them again. Only ever "
            "about the caller."
        ),
    },
    {
        "name": "users",
        "description": (
            "A user's own record and attributes — and, for a platform admin, "
            "another user's. Every endpoint here requires a "
            "Supabase bearer token, and resolves it to a local user through "
            "`users.auth_id` — the token's subject is the vendor's identifier "
            "and is never exposed. "
            "Authorization is profile existence, not a role column: a mentor is "
            "someone with an approved mentor profile, and an admin is someone "
            "holding a live grant. `primary_role` only picks a dashboard.\n\n"
            "Reading another user's records requires a **live** admin grant; "
            "anyone else receives 404, indistinguishable from a user that does "
            "not exist."
        ),
    },
]


class SendWhatWasQueued:
    """Send the email a request queued, and set up the session it confirmed
    (decision 401), as soon as its response has gone.

    **The outbox was drained only by the hourly sweep**, so a booking
    confirmation, an accept or a decline could arrive up to an hour late (owner,
    2026-10-09: urgent). Each request now collects the rows `enqueue` wrote and,
    once its response has been sent, sends exactly those in a session of its
    own, so the reply is not slowed and a rolled-back request sends nothing. A
    failed send stays pending for the sweep, which still runs.

    **Plain ASGI, like the other middlewares here**, not `BaseHTTPMiddleware`:
    that one wraps the request body stream, and a response sent before the body
    was read (a 401 on an upload) never reached the client (CI on #401,
    `test_a_real_multipart_upload_survives_http_framing`). Wired here because
    this is the composition root: the send needs the outbox and the provider,
    which the `api` layer may not import.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        rows, token = collect_queued()
        try:
            await self.app(scope, receive, send)
        finally:
            stop_collecting(token)
        if not rows:
            return
        state = scope["app"].state
        settings = state.settings
        # **Only with a real provider.** Without one, sending now would spend
        # each row's bounded attempts on a notifier that delivers nothing; the
        # rows are left for the sweep, exactly as before this existed.
        notifier = wired(state, "notifier", lambda: live_notifier(settings))
        # The same for pushes (decision 312): none while push is off.
        web_push = sender_for(state, settings)
        # And contact tags (decision 372): none without an Emailit key.
        tagger = sending(getattr(state, "audiences", None))

        async def set_up(session: AsyncSession, session_id: UUID, queued_at: dt.datetime) -> bool:
            """A session this request confirmed, wired only when there is one."""
            follow_ups = session_follow_ups(Request(scope))
            return await set_up_session(session, session_id, queued_at, follow_ups=follow_ups)

        # The app has returned, so the response is already with the client.
        await deliver(
            wired(state, "session_factory", get_session_factory),
            notifier=notifier,
            web_push=web_push,
            settings=settings,
            ids=list(rows),
            audiences=tagger,
            set_up=set_up,
        )


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    """At shutdown, give the error reports still in flight `SHUTDOWN_DEADLINE`
    seconds in all, so a redeploy after a burst of 500s does not drop them, and
    close the database connections."""
    yield
    reporter = getattr(application.state, "error_reporter", None)
    if reporter is not None:
        await reporter.drain(SHUTDOWN_DEADLINE)
    # Last: closing waits on the network, and must not cost the reports above.
    await close_engines()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the application.

    Takes settings as an argument so tests construct an app without touching the
    process environment or the cached ``get_settings`` singleton.
    """
    resolved = settings or get_settings()
    # **Production refuses to start half-configured.** Unset, most providers
    # fall back to a null adapter, and the service would pass its health check
    # while sending nothing; every gap is named at once, not one per deploy.
    if resolved.environment == "production" and (gaps := production_gaps(resolved)):
        raise ConfigurationError("Not fit for production: " + "; ".join(gaps) + ".")
    # Switched on but unconfigured, each of these would queue its work and send
    # none of it, or thank a sender nobody reads, with nothing saying so.
    for switch, gaps_of in (
        ("analytics_enabled", analytics_gaps),
        ("emailit_member_sync_enabled", member_sync_gaps),
        ("site_requests_enabled", site_requests_gaps),
    ):
        if gaps := gaps_of(resolved):
            raise ConfigurationError(f"{env_key(switch)} is on but " + "; ".join(gaps) + ".")
    # A BCC copies the team, so only on an email only staff receive.
    if gaps := email_bcc_gaps(resolved):
        raise ConfigurationError("; ".join(gaps) + ".")
    # The writing assistant's key is parsed at boot while it is on (decision 267).
    if resolved.writing_assist_enabled and resolved.ai_router_private_key is not None:
        load_signing_key(resolved.ai_router_private_key.get_secret_value())
    # Before anything logs, so the first line is already structured (ADR 0030).
    configure_logging(resolved)
    configure_sentry(resolved)
    application = FastAPI(
        title="EduFurther API",
        version="0.1.0",
        debug=resolved.debug,
        openapi_tags=OPENAPI_TAGS,
        lifespan=_lifespan,
    )
    # Registered before the routers so every failure below leaves in the same
    # shape — RFC 9457 Problem Details, never FastAPI's own `{"detail": ...}`.
    errors.register(application)
    # Here, not in `errors`, because only the wiring layer may name a driver's error.
    application.add_exception_handler(
        NoConnectionFree, errors.database_busy_handler(MACHINE_ROUTES)
    )
    errors.document_problem_422(application)
    errors.document_preview(application, header=PREVIEW_HEADER, read_only_methods=READ_ONLY_METHODS)

    # A ceiling on the request body, by declared length and then by counting the
    # bytes that arrive. It has to be middleware: FastAPI parses the multipart
    # form to resolve an `UploadFile`, spooling the whole body to disk, and only
    # then runs the endpoint — so a check written there limits nothing.
    #
    # Registered before CORS, which puts CORS *outside* it (Starlette wraps in
    # reverse). That is the order we want: a 413 still leaves with its CORS
    # headers, so a browser sees the refusal instead of an opaque network error.
    application.add_middleware(BodyLimitMiddleware)

    # The origin lock (#426, decision 304), only while a secret is configured.
    # Outside the body limit, so a refused request reads no body; inside the
    # per-viewer headers, the request id and CORS, so its 403 carries all three.
    if secrets := resolved.edge_proxy_secrets():
        application.add_middleware(EdgeProxyMiddleware, secrets=secrets, exempt=MACHINE_ROUTES)

    # Inside CORS for the same reason as the body limit: every response under
    # the per-viewer prefixes, a `404` included, leaves with its cache headers.
    application.add_middleware(PerViewerHeadersMiddleware)

    # Any position works: every middleware wraps the endpoint, so this one sees
    # every row the endpoint queues. Inside CORS, which is added after it.
    application.add_middleware(SendWhatWasQueued)

    # Added only when origins are configured. An empty list would install a
    # middleware that allows nothing, which is indistinguishable from no CORS at
    # all until somebody adds an origin and cannot work out why it is ignored.
    #
    # Every list is explicit, and that is a requirement rather than a style: with
    # `allow_credentials=True`, Starlette refuses `*` for origins, methods *and*
    # headers. The frontend sends an `Authorization` header (ADR 0009), so
    # credentials are on and the wildcards are therefore unavailable.
    # **The app carries its own settings**, the way it already carries its
    # session factory and token verifier. Without this a dependency calling
    # `get_settings()` reads the process-wide cache, so an app built for a test
    # — or a second app in one process — silently runs on somebody else's
    # configuration. Found by a callback suite whose signing key was configured
    # on the app and ignored by the verifier.
    application.state.settings = resolved
    # Per app, so a test's app starts with an empty budget (decision 242).
    application.state.free_busy_budget = SlidingWindow(
        resolved.free_busy_calls_per_minute, window_seconds=60.0
    )
    # Profile link tracking's budget (decision 347).
    application.state.link_events_budget = SlidingWindow(
        resolved.link_events_per_minute, window_seconds=60.0
    )
    # The public Platform wrap's budget (decision 379).
    application.state.platform_wrap_public_budget = SlidingWindow(
        resolved.platform_wrap_public_per_minute, window_seconds=60.0
    )
    # Ten times that for every read, spent before the database is touched.
    application.state.platform_wrap_public_lookups = SlidingWindow(
        10 * resolved.platform_wrap_public_per_minute, window_seconds=60.0
    )
    # Its pages, each kept five minutes, so the page budget only meters misses.
    application.state.platform_wrap_public_pages = KeptPages()
    # The public site's pages (PRD 36): one budget for every read, and the
    # pages themselves, each kept ten minutes.
    application.state.site_reads_budget = SlidingWindow(SITE_READS_PER_MINUTE, window_seconds=60.0)
    application.state.site_pages = KeptPages()
    # The site's forms: every sender together, then per address (PRD 36).
    application.state.site_requests_budget = SlidingWindow(
        SITE_REQUESTS_TOGETHER_PER_HOUR, window_seconds=3600.0
    )
    application.state.site_request_hours = KeyedSlidingWindows(
        SITE_REQUESTS_PER_HOUR, 3600.0, max_keys=SITE_REQUEST_KEYS
    )
    application.state.site_request_days = KeyedSlidingWindows(
        SITE_REQUESTS_PER_DAY, 24 * 3600.0, max_keys=SITE_REQUEST_KEYS
    )
    # The call page's tokens and reports, per person and endpoint (decision 393).
    application.state.call_page_windows = KeyedSlidingWindows(
        CALL_PAGE_REQUESTS_PER_WINDOW, CALL_PAGE_WINDOW_SECONDS, max_keys=CALL_PAGE_KEYS
    )
    # Thank-you video upload URLs, per invite (decision 372).
    application.state.thank_you_upload_windows = KeyedSlidingWindows(
        UPLOADS_PER_INVITE, UPLOAD_WINDOW_SECONDS, max_keys=UPLOAD_WINDOW_KEYS
    )
    # Built once, so a malformed Mux signing key stops startup rather than a
    # request; the null adapters when unconfigured (decision 372).
    application.state.video_host = video_host_for(resolved)
    application.state.audiences = audiences_for(resolved)
    # PostHog's half of the error trial (decision 339); `None` while it is off.
    application.state.error_reporter = error_reporter_for(resolved)

    # Outside everything but CORS, so a refusal from the body limit carries an
    # id too, and CORS can expose the header it adds.
    application.add_middleware(RequestIdMiddleware)

    if resolved.cors_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=resolved.cors_origins,
            allow_credentials=True,
            # Every method a route serves; `test_cors` reads them from the spec.
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            # `Accept`, `Accept-Language`, `Content-Language` and `Content-Type`
            # are always allowed by the middleware; `Authorization` is not, and
            # is the one this API cannot work without. `Idempotency-Key` is
            # what booking and admin grants send (ADR 0024): missing here, the
            # browser drops a cross-origin booking before it leaves.
            # `X-EF-Preview` names an admin's preview (decision 313).
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", PREVIEW_HEADER],
            # Response headers a browser hides from another origin's script
            # unless exposed: the replay flag a retry reads, a created
            # resource's `Location`, and a rate limit's `Retry-After` (#281).
            expose_headers=[REPLAYED_HEADER, "Location", "Retry-After", REQUEST_ID_HEADER],
        )
    application.include_router(health.router)
    application.include_router(users.router)
    application.include_router(catalogue.router)
    application.include_router(featured.router)
    application.include_router(mentor_schools.router)
    application.include_router(mentors.router)
    application.include_router(user_attributes.router)
    application.include_router(availability.router)
    application.include_router(slots.router)
    application.include_router(site.router)
    application.include_router(thank_you_videos.router)
    application.include_router(session_types.router)
    application.include_router(me_session_types.router)
    application.include_router(me_calendar.router)
    application.include_router(me_calendar.callback_router)
    application.include_router(me_conferencing.router)
    application.include_router(me_intake.router)
    application.include_router(me_interest.router)
    application.include_router(me_links.router)
    application.include_router(me_mentor_stats.router)
    application.include_router(me_mentors.router)
    application.include_router(me_mentor_matches.router)
    application.include_router(me_mentee_stats.router)
    application.include_router(me_messages.router)
    application.include_router(message_files.router)
    application.include_router(intake_files.router)
    application.include_router(me_onboarding.router)
    application.include_router(me_mentor_application.router)
    application.include_router(me_referrals.router)
    application.include_router(me_attribution.router)
    application.include_router(me_notices.router)
    application.include_router(me_thank_you.router)
    application.include_router(wraps.router)
    application.include_router(invites.router)
    application.include_router(me_reviews.router)
    application.include_router(me_writing_assist.router)
    application.include_router(push.router)
    application.include_router(callbacks.router)
    application.include_router(internal_jobs.router)
    application.include_router(sessions.router)
    application.include_router(session_call.router)
    application.include_router(reviews.router)
    application.include_router(admin.router)
    application.include_router(admin_analytics.router)
    application.include_router(admin_credits.router)
    application.include_router(admin_mentors.router)
    application.include_router(admin_sessions.router)
    application.include_router(admin_preview.router)
    application.include_router(admin_users.router)
    application.include_router(admin_thank_you_videos.router)
    application.include_router(admin_emails.router)
    return application


app = create_app()
