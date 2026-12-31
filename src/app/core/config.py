"""Every piece of configuration enters the process here.

No module outside this one reads ``os.environ``. Secrets are ``SecretStr`` so an
accidental log line or repr renders ``**********`` instead of the value.

**Only names generic enough to collide carry the ``EDUFURTHER_`` prefix.**
``ENVIRONMENT`` and ``DEBUG`` are words a host, a base image or another tool may
already be using, so those two keep it. ``SUPABASE_URL`` and ``BUBBLE_API_TOKEN``
name their own vendor and cannot plausibly mean anything else, so they do not —
and ``DATABASE_URL`` unprefixed is a small bonus, since most managed platforms
inject exactly that name.

**What this cost.** The old blanket prefix let one validator catch *any*
misspelling: anything starting with ``EDUFURTHER_`` that was not a field was a
typo, provably. That is now only true for the two prefixed keys. A misspelled
``SUPABSE_URL`` is indistinguishable from an unrelated host variable and passes
silently, leaving the default in place — the exact failure mode the old guard
existed to prevent, now reachable for six of the eight settings.

The guard below does the one thing it still can: it catches every *old* key,
because those are known strings. It cannot do more. Said plainly here rather
than left for someone to discover, and a real reason to keep secrets out of
optional fields whose absence is silent.
"""

import base64
import binascii
import datetime as dt
import json
import os
import re
from functools import lru_cache
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import (
    AwareDatetime,
    EmailStr,
    Field,
    SecretStr,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ENV_PREFIX = "EDUFURTHER_"

#: Which dotenv file to read. ``ENV_FILE=.env.staging`` selects a whole
#: environment rather than five variables edited by hand — and editing four of
#: five is the mistake the validator at the bottom of this class refuses.
#:
#: Read here, at import, which is the one place in this project permitted to
#: consult the environment directly. That pairs with ``get_settings`` being
#: cached: one process reads one file, and nothing switches mid-run.
ENV_FILE = os.environ.get("ENV_FILE", ".env")

#: A Supabase project ref: 20 characters today. Read from 16 up, so a ref
#: mangled in a paste is still compared, and refused, rather than passed over.
_REF = r"[a-z0-9]{16,}"
#: Where a ref sits in a direct host and in the pooler's user name: the one
#: statement of each, for every guard that asks which project a value names.
SUPABASE_DIRECT_HOST = rf"db\.({_REF})\.supabase\.co"
SUPABASE_POOLER_USER = rf"postgres\.({_REF})"

#: The ref as it appears in each value that carries one: the
#: pooler puts it in the username (``postgres.<ref>``), the direct connection in
#: the host (``db.<ref>.supabase.co``), and both URLs in the subdomain.
#:
#: Anything else yields ``None`` and takes no part in the comparison — a
#: ``localhost`` DSN names no project, so it cannot contradict one.
_PROJECT_REF_PATTERNS = (
    re.compile(rf"://{SUPABASE_POOLER_USER}[:@]"),
    re.compile(rf"@{SUPABASE_DIRECT_HOST}"),
    re.compile(rf"https://({_REF})\.supabase\.co"),
)


def supabase_project_ref(value: str) -> str | None:
    """The Supabase project a value names, or ``None`` if it names none."""
    for pattern in _PROJECT_REF_PATTERNS:
        if match := pattern.search(value):
            return match.group(1)
    return None


#: The only fields whose environment key keeps the prefix. Both are single
#: generic words; everything else names its own subject.
PREFIXED_FIELDS = frozenset({"environment", "debug"})

Environment = Literal["local", "ci", "staging", "production"]

#: The QStash origin every deployment gets unless it says otherwise.
#:
#: **EU, because that is what `qstash.upstash.io` is.** Upstash's own SDKs
#: default here, so matching them keeps a deployment that never sets
#: `QSTASH_URL` behaving the way its documentation says it will.
QSTASH_EU = "https://qstash.upstash.io"
#: Emailit's public API, version 2 (https://emailit.com/docs/api-reference/).
EMAILIT_API = "https://api.emailit.com/v2"

#: The senders a template value may name before its id (ADR 0025 section 3), as
#: ``emailit:tem_abc``. A value with no prefix is the channel's default sender.
LOOPS = "loops"
EMAILIT = "emailit"
ZERNIO = "zernio"
TEMPLATE_PROVIDERS = frozenset({LOOPS, EMAILIT, ZERNIO})


def split_template(value: str) -> tuple[str | None, str]:
    """``(provider, id)`` from a template value: the one place the prefix is read.

    ``None`` when the value names no provider. **An unknown prefix raises**
    rather than being stripped: a typo such as ``emialit:`` would otherwise send
    through the default provider a template id it does not know.
    """
    head, sep, tail = value.partition(":")
    if not sep:
        return None, value
    provider = head.strip().lower()
    if provider not in TEMPLATE_PROVIDERS:
        raise ValueError(
            f"template {value!r} names an unknown provider {head!r}; "
            f"use one of {sorted(TEMPLATE_PROVIDERS)} or no prefix"
        )
    return provider, tail.strip()


#: The ceiling on every rung of the credit ladder.
#:
#: **A tripwire, not a product rule**, and far below the `smallint` limit that
#: makes a bound necessary at all: the mistake worth catching is a typed zero too
#: many. Three becoming thirty is plausible configuration; three becoming three
#: hundred is not.
#:
#: Change it deliberately if the economics ever need more — anything at or below
#: 32767 is safe from the database's point of view.
CREDIT_CEILING = 100

#: Bytes in a megabyte as every size limit here counts one (binary), so a
#: figure quoted in MB is always `its bytes // MIB`.
MIB = 1024 * 1024

#: The largest body this API will read, for any route; `api/limits.py` refuses
#: past it. Here rather than there so `INTAKE_FILE_CEILING` is derived from it.
#:
#: Set from the image limit because uploads are the only thing here that is not
#: small JSON — a route needing more would be a decision, not a default. Held
#: separately from `domain.images.MAX_UPLOAD_BYTES` on purpose: that one is a
#: rule about an image, this one is a rule about a request, and collapsing them
#: would mean a change to either silently moving the other.
MAX_BODY_BYTES = 6 * MIB

#: The largest intake file this service can be configured to accept.
#:
#: **Below the request-body limit, with room for the multipart envelope.**
#: `api/limits.py` refuses any body over `MAX_BODY_BYTES` before the route
#: runs, so a file limit at or above it would promise a size the transport
#: never delivers.
INTAKE_FILE_CEILING = MAX_BODY_BYTES - 64 * 1024

#: The widest booking window this service can be configured to allow, in days —
#: the `booking_window_days_sane` CHECK's bound, so a configured maximum can
#: never exceed what the columns hold. It also bounds one `/slots` range, which
#: follows the configured maximum.
BOOKING_WINDOW_CEILING = 365

#: The notice an offering may require, in minutes: 24 to 72 hours (#104).
#: Here rather than in `domain/availability.py`, which imports this module, so
#: the smallest window below can be derived from it without an import cycle;
#: `MIN_NOTICE_MINUTES` there is built from these two.
NOTICE_FLOOR_MINUTES = 1440
NOTICE_CEILING_MINUTES = 4320

#: The shortest booking window a mentor may choose: a week (owner, 2026-11-21,
#: decision 361). The platform default is configuration, not this constant:
#: `DEFAULT_BOOKING_WINDOW_DAYS=14` is set on dev and production, and the code
#: default below stays 56 for any deployment that sets nothing.
BOOKING_WINDOW_FLOOR_DAYS = 7

#: The shortest booking window anything may use (#221, #311). Every slot starts
#: at least its notice from now and before `now + window`, so a window no longer
#: than the notice offers nothing. Never below the **longest** allowed notice
#: plus a day, so no allowed pair of window and notice is empty, and clamping to
#: the platform maximum can never silently switch an offering off; and never
#: below the product floor above.
MIN_BOOKING_WINDOW_DAYS = max(NOTICE_CEILING_MINUTES // (24 * 60) + 1, BOOKING_WINDOW_FLOOR_DAYS)

#: How long an offered time is held for its mentee (#230), in hours. Here so the
#: response window's ceiling below can be derived from it; `SUGGESTION_HOLD` in
#: `domain/suggestions.py` is built from it.
SUGGESTION_HOLD_HOURS = 2

#: The longest response window a deployment may set (decision 278). The
#: mentor's time to answer is the notice given less the window, and the least
#: notice a request can carry is the 24-hour floor less a held offer's two hours
#: (an offered time's notice is measured from the offer). Four hours of that is
#: kept for the mentor, so no permitted request is born expired or nearly so.
RESPONSE_WINDOW_CEILING_HOURS = NOTICE_FLOOR_MINUTES // 60 - SUGGESTION_HOLD_HOURS - 4

#: The shortest front-end proxy secret accepted (#426): `openssl rand -hex 32`
#: gives 64 characters, and anything a person might type is far below this.
EDGE_PROXY_SECRET_MIN_LENGTH = 32
_PROXY_SECRET = re.compile(rf"[!-~]{{{EDGE_PROXY_SECRET_MIN_LENGTH},}}")


#: VAPID key sizes (RFC 8292): an uncompressed P-256 point, a P-256 scalar.
VAPID_PUBLIC_KEY_BYTES = 65
VAPID_PRIVATE_KEY_BYTES = 32

#: The URL-safe base64 alphabet, as a regex character class's body: what
#: `secrets.token_urlsafe` draws from. The one spelling of it (non-negotiable
#: 8); here because `core` is the lowest layer every user of it may import.
URL_SAFE_CHARACTERS = "A-Za-z0-9_-"

#: The base64url alphabet, optionally padded: the server's VAPID keys and a
#: browser's push keys both come in it (`domain.push.KEY_PATTERN` is this).
BASE64URL_PATTERN = f"^[{URL_SAFE_CHARACTERS}]+={{0,2}}$"


def base64url_bytes(value: str) -> bytes | None:
    """`value` decoded as base64url, padded or not; `None` if it is not."""
    if not re.fullmatch(BASE64URL_PATTERN, value):
        return None
    try:
        return base64.urlsafe_b64decode(value.rstrip("=") + "=" * (-len(value.rstrip("=")) % 4))
    except binascii.Error, ValueError:
        return None


def _vapid_public_half(private: bytes) -> bytes | None:
    """The uncompressed public point of a raw P-256 private key, or `None` when
    the bytes are not a valid key (zero, or not below the curve order)."""
    try:
        key = ec.derive_private_key(int.from_bytes(private, "big"), ec.SECP256R1())
    except ValueError:
        return None
    return key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)


def env_key(field: str) -> str:
    """The environment variable a field is read from.

    One function, so the prefix rule has a single representation — the guard and
    the field declarations below both ask it rather than each spelling the rule
    out.
    """
    prefix = ENV_PREFIX if field in PREFIXED_FIELDS else ""
    return f"{prefix}{field}".upper()


class Settings(BaseSettings):
    """Process configuration, read from the environment and an optional ``.env``."""

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        # The prefix stays the *default*, and the fields that do not need it opt
        # out with an explicit alias below.
        #
        # Inverted deliberately. Dropping `env_prefix` entirely and aliasing the
        # two that keep it looked tidier and was wrong: `populate_by_name` then
        # also matches the bare field name, so a host-set `DEBUG=true` was read
        # straight into the setting — defeating the only reason those two are
        # prefixed. Caught by `test_the_two_collision_prone_keys_keep_their_prefix`.
        env_prefix=ENV_PREFIX,
        # So `Settings(environment="ci")` still works for the fields that carry an
        # alias. Safe here: the name-based lookup a settings source then performs
        # is the *prefixed* one, which is a stale key, and the guard rejects it.
        populate_by_name=True,
        extra="ignore",
        # A refused setting's error names the field and the rule, never the
        # value: a model validator's error otherwise carries every raw input,
        # secrets included, into the start-up log.
        hide_input_in_errors=True,
    )

    environment: Environment = "local"
    debug: bool = False

    # ------------------------------------------------------------------
    # Observability (ADR 0030)

    #: The lowest level written. INFO in every deployed environment: the
    #: business events (`extra=` fields) are logged at INFO.
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = Field(
        default="INFO", validation_alias=env_key("log_level")
    )
    #: `json` for a log platform, `console` for a person. Unset means console
    #: locally and in CI, JSON anywhere deployed.
    log_format: Literal["json", "console"] | None = Field(
        default=None, validation_alias=env_key("log_format")
    )
    #: Where errors are reported. **Unset means Sentry is off** — the switch is
    #: this value, not the environment name (owner, 2026-10-12: production
    #: now, development later). A secret because it lets anyone file events.
    sentry_dsn: SecretStr | None = Field(default=None, validation_alias=env_key("sentry_dsn"))
    #: The share of requests traced for performance. Zero keeps Sentry to
    #: errors only, at no tracing cost, until somebody decides otherwise.
    sentry_traces_sample_rate: float = Field(
        default=0.0, ge=0.0, le=1.0, validation_alias=env_key("sentry_traces_sample_rate")
    )
    #: The commit Railway deployed, which Railway sets itself; Sentry's
    #: `release`, so an error names the build it came from.
    railway_git_commit_sha: str | None = Field(
        default=None, validation_alias=env_key("railway_git_commit_sha")
    )

    # ------------------------------------------------------------------
    # The credit ladder
    #
    # **Configuration because the economics are still moving**, not because the
    # rules are. What each grant *means* stays in `domain/credits.py`; these are
    # only the sizes, and `credit_ladder(settings)` there is the single reader.
    #
    # Named `CREDIT_*` in the environment rather than a bare `MONTHLY_ALLOWANCE`:
    # these sit beside a platform's worth of other variables, and a name that
    # generic is one somebody else eventually sets for something else.
    #
    # Defaults are the values the product shipped with, so an unset environment
    # behaves exactly as before. Every one is `gt=0`: a grant of zero is a lot
    # `ck_credit_lots_quantity_granted_positive` refuses at the database, and a
    # negative one is a debit wearing a grant's name.
    #
    # **And every one is bounded**, which is not symmetry for its own sake.
    # These flow into `credit_lots.quantity_granted`, a `smallint`, so a value
    # above 32767 passes startup validation and then fails at *insert* — a
    # configuration mistake surfacing on the 1st, inside a scheduled job nobody
    # is watching, as a database range error rather than at boot where it
    # belongs. `CREDIT_MONTHLY_ALLOWANCE` also caps what an admin may hand out
    # in one action, so an unbounded value is unbounded authority too.
    # ------------------------------------------------------------------

    #: Level 1's month (decision 308): a mentee who finished onboarding.
    credit_starter_grant: int = Field(
        default=1, gt=0, le=CREDIT_CEILING, validation_alias=env_key("credit_starter_grant")
    )

    #: Level 2's month: a session attended, or an invite of theirs qualified
    #: (decision 370). The name predates the
    #: levels, when this was a one-off bonus; it is kept so no deployment has
    #: to change a variable.
    credit_referral_unlock_grant: int = Field(
        default=2, gt=0, le=CREDIT_CEILING, validation_alias=env_key("credit_referral_unlock_grant")
    )

    #: Level 3's month: invited and attended (the unlock). Also the cap on what
    #: a migrated user may carry in and on one admin grant.
    credit_monthly_allowance: int = Field(
        default=3, gt=0, le=CREDIT_CEILING, validation_alias=env_key("credit_monthly_allowance")
    )

    #: How old a mentor's stored next free time may get before the refresh job
    #: recomputes it anyway (ADR 0029). Only Google-side changes need this — a
    #: change here marks the mentor stale at once. Keep it at or above the
    #: job's cron interval, or every run recomputes every mentor.
    next_available_max_age_minutes: int = Field(
        default=5, ge=1, le=1440, validation_alias=env_key("next_available_max_age_minutes")
    )

    #: How far ahead any offering may be booked, and what one inherits when
    #: neither it nor its mentor sets a window (#204, Round 5). Configuration so
    #: product can move them without a code change; `booking_window(settings)`
    #: in `domain/availability.py` is the single reader. Lowering the maximum
    #: clamps stored windows on read, and raising it back restores them.
    max_booking_window_days: int = Field(
        default=56,
        ge=MIN_BOOKING_WINDOW_DAYS,
        le=BOOKING_WINDOW_CEILING,
        validation_alias=env_key("max_booking_window_days"),
    )
    default_booking_window_days: int = Field(
        default=56,
        ge=MIN_BOOKING_WINDOW_DAYS,
        le=BOOKING_WINDOW_CEILING,
        validation_alias=env_key("default_booking_window_days"),
    )

    #: Whether a booking must answer every **required** intake question (#207).
    #: **Off until the frontend's questions step ships** — the live booking flow
    #: sends no `answers`, so enforcing would refuse every booking of an offering
    #: with a required question. Everything else about answers is checked either
    #: way: an answer that *is* sent must fit the form. Turned on per environment
    #: once the frontend asks for answers (tracked in #283).
    require_intake_answers: bool = Field(
        default=False, validation_alias=env_key("require_intake_answers")
    )

    #: How long after writing a review its author may still correct it. What the
    #: rule *means* stays in `domain/reviews.py`, and `edit_window(settings)`
    #: there is the single reader — the `PATCH` guard and `editable_until` both
    #: go through it. Capped at a day: a window that runs into weeks is an
    #: amendment right, which the product decided against.
    review_edit_window_minutes: int = Field(
        default=10, ge=1, le=1440, validation_alias=env_key("review_edit_window_minutes")
    )

    #: How many minutes before the start a party may press Join, which is also
    #: when the room and its tokens open. Owner, 2026-10-08: ten, as a setting.
    #: What it *means* stays in `domain/attendance.py`, and `join_opens(settings)`
    #: there is the single reader. **Capped at the cancellation cutoff, ten**
    #: (Codex on #391): opening earlier would let one party be marked present
    #: and enter while the other could still cancel. The cap repeats
    #: `domain.attendance.JOIN_LEAD_CEILING` as a literal, because config may not
    #: import the domain; a test pins the two. Zero opens it at the start.
    #: Arrivals still stop as `join_window` defines.
    join_window_opens_minutes: int = Field(
        default=10, ge=0, le=10, validation_alias=env_key("join_window_opens_minutes")
    )

    #: Minutes after a session's scheduled end during which a party may still
    #: (re)enter the call, for an overrun with a dropped connection (owner,
    #: 2026-11-22: 45 in production). Unset is 0: the scheduled end. Read only
    #: through `domain.attendance.call_grace`. **Capped at 60**, the ceiling
    #: rooms are made with (`CALL_GRACE_CEILING`, repeated here as a literal
    #: because config may not import the domain; a test pins the two).
    call_grace_after_end_minutes: int = Field(
        default=0, ge=0, le=60, validation_alias=env_key("call_grace_after_end_minutes")
    )

    #: How many hours' notice a mentee's cancellation needs for the credit to
    #: come back (decision 229; a deploy setting since the owner's call of
    #: 2026-10-10). Read through `domain.refunds.refund_policy`, the one reader.
    #: **A whole, positive number of hours, or the boot fails**: zero would
    #: refund every late cancellation and garbage nothing, both silently. Not
    #: the ten-minute `CANCELLATION_CUTOFF`, which decides whether cancelling is
    #: allowed at all. **At most a year**, far past any real window and far
    #: short of the overflow a slipped extra zero would raise on every read.
    mentee_cancel_refund_hours: int = Field(
        default=12, gt=0, le=8760, validation_alias=env_key("mentee_cancel_refund_hours")
    )

    #: How long before a session a request must be answered, in hours (decision
    #: 278; owner, 2026-10-19): unanswered by then, it expires. Read through
    #: `domain.sessions.response_window`, the one reader. **A whole number from 1
    #: to `RESPONSE_WINDOW_CEILING_HOURS`, or the boot fails**: above it, a
    #: request booked at the notice floor would leave its mentor almost no time.
    #: A change applies to new requests only; a stored deadline is never moved.
    response_window_hours: int = Field(
        default=12,
        ge=1,
        le=RESPONSE_WINDOW_CEILING_HOURS,
        validation_alias=env_key("response_window_hours"),
    )

    #: How many hours after an account is created it may still claim an invite
    #: (decision 264; owner, 2026-10-17). Read through
    #: `domain.referrals.claim_window`, the one reader. A setting so a dev
    #: deployment can shorten it to test the rule. **A whole, positive number of
    #: hours, or the boot fails**: zero would refuse every claim, silently. At
    #: most a year, as for the refund window.
    invite_claim_window_hours: int = Field(
        default=168, gt=0, le=8760, validation_alias=env_key("invite_claim_window_hours")
    )

    # ``NoDecode`` is load-bearing, not decoration. Without it pydantic-settings
    # JSON-decodes a complex type *inside the settings source*, before any
    # validator runs, and a bare origin typed into a cloud console fails as
    # ``SettingsError: error parsing value for field "cors_origins"`` — a message
    # naming neither the value nor the expected shape, from a field that at the
    # time was wired to nothing. That took a deploy to diagnose.
    cors_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=list, validation_alias=env_key("cors_origins")
    )

    #: Which template stands for which message, as ``{notification: id}``.
    #:
    #: **``NoDecode`` for the same reason ``cors_origins`` has it**, and the
    #: reason is a deploy that took an afternoon to diagnose: without it
    #: pydantic-settings JSON-decodes the value inside the settings source,
    #: before any validator runs, and a malformed entry fails as
    #: ``SettingsError`` naming neither the value nor the expected shape.
    #:
    #: Both spellings are accepted, for the same reason as there — JSON is what
    #: ``.env.example`` documents, and ``a=1,b=2`` is what a person types into a
    #: cloud console form field that gives no hint a map is wanted. Supporting
    #: one and not the other breaks somebody, and the breakage is a service that
    #: will not start.
    #:
    #: **Typed ``dict[str, str]``, not keyed on the message vocabulary**, and
    #: that is the layer boundary rather than a preference: ``core`` may import
    #: nothing, so it cannot name a ``domain`` enum. The adapter resolves a
    #: `Notification` against this map and raises ``ConfigurationError`` when
    #: there is no entry — which is where that error's own docstring says it
    #: belongs, *"raised where the setting is consumed rather than at startup"*.
    #:
    #: Not a ``SecretStr``: a template id names a message, and hiding it would
    #: only make an operator's misconfiguration harder to read.
    email_templates: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, validation_alias=env_key("email_templates")
    )

    #: Same shape, separate map. **Not one map with two columns**: a message
    #: exists on one channel long before the other, since email reaches
    #: everybody today and WhatsApp reaches nobody until phone numbers are
    #: collected — and a single map would make the absent half look like a
    #: mistake rather than a phase.
    #:
    #: Every WhatsApp send is business-initiated and therefore outside the
    #: 24-hour customer-service window, so each of these must be a template Meta
    #: has approved. That approval has a lead time nobody here controls, which
    #: is the strongest argument for the ids living in configuration rather than
    #: in code.
    whatsapp_templates: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, validation_alias=env_key("whatsapp_templates")
    )

    #: Who is BCC'd on an email Emailit sends, as ``{notification: address}``
    #: (one address, or several comma-separated in the JSON spelling). Emailit
    #: only: a Loops template carries its own BCC, set in Loops. Only an email
    #: only staff receive may carry one, checked at start-up
    #: (`notifications.email_bcc_gaps`; ``core`` cannot name the emails).
    email_bcc: Annotated[dict[str, str], NoDecode] = Field(
        default_factory=dict, validation_alias=env_key("email_bcc")
    )

    @field_validator("email_templates", "whatsapp_templates", "email_bcc", mode="before")
    @classmethod
    def accept_json_or_key_value_pairs(cls, value: object) -> object:
        """Take either spelling, because both have a legitimate author.

        Anything that is not a string — a real mapping from code, as the tests
        pass — is handed straight on to normal field validation. Disabling the
        decoder must not also disable the type check.
        """
        if not isinstance(value, str):
            return value

        text = value.strip()
        if not text:
            return {}
        if text.startswith("{"):
            # Let a malformed object raise here: inside a validator it becomes a
            # ``ValidationError`` naming the field, rather than the opaque
            # ``SettingsError`` the annotation above exists to avoid.
            return json.loads(text)
        return dict(
            part.split("=", 1) for part in (p.strip() for p in text.split(",")) if "=" in part
        )

    @field_validator("daily_webhook_secret")
    @classmethod
    def a_base64_webhook_secret(cls, value: SecretStr | None) -> SecretStr | None:
        """Daily's secret: base64, at least 16 bytes, or not configured at all.

        **Blank is not configured** (security review, #382). It is how
        `.env.example` ships and how a Railway variable starts, and an HMAC
        under an empty key is one any caller can compute: read as a key, it
        would accept forged attendance. As ``None`` it refuses every delivery.
        A value that is not base64 or decodes to under 16 bytes is refused at
        start-up rather than verifying deliveries against a guessable key.
        """
        if value is None or not value.get_secret_value().strip():
            return None
        try:
            key = base64.b64decode(value.get_secret_value(), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("DAILY_WEBHOOK_SECRET must be base64") from exc
        if len(key) < 16:
            raise ValueError("DAILY_WEBHOOK_SECRET must decode to at least 16 bytes")
        return value

    @field_validator("app_base_url", "analytics_host", "analytics_api_host", "emailit_api_base")
    @classmethod
    def an_absolute_web_origin(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Every link into the app is this with a path appended, in emails and on
        calendar invites, so a value that cannot take one is refused at start-up:
        no web scheme sends links no client can open, no host is no link at all,
        and a query or fragment swallows the path (Codex on #390 —
        ``?tenant=a/sessions/{id}`` opens the home page). A path prefix is
        fine. Unset stays allowed: then a message that links fails rather than
        sends. The analytics host takes its endpoint path the same way.
        """
        if not value:
            return value
        parts = urlsplit(value)
        name = env_key(str(info.field_name))
        if parts.scheme not in ("https", "http") or not parts.netloc:
            raise ValueError(f"{name} must be an absolute http(s) URL")
        if parts.query or parts.fragment or value.rstrip("/").endswith(("?", "#")):
            raise ValueError(f"{name} must not carry a query or fragment")
        return value

    @field_validator(
        "cors_origins",
        "thank_you_review_emails",
        "nonprod_allowed_recipients",
        "site_review_hidden_ids",
        mode="before",
    )
    @classmethod
    def accept_json_or_a_comma_separated_list(cls, value: object) -> object:
        """Take either spelling, because both have a legitimate author.

        JSON is what ``.env.example`` documents and what any existing
        configuration already uses; comma-separated is what a person types into a
        form field that gives no hint a list is wanted. Supporting one and not the
        other breaks somebody, and the breakage is a service that will not start.

        Anything that is not a string — a real list from code, as the tests and
        ``create_app`` pass — is handed straight on to normal field validation.
        Disabling the decoder must not also disable the type check.
        """
        if not isinstance(value, str):
            return value

        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            # Let a malformed array raise here: inside a validator it becomes a
            # ``ValidationError`` naming the field, rather than the opaque
            # ``SettingsError`` this whole annotation exists to avoid.
            return json.loads(text)
        return [part.strip() for part in text.split(",") if part.strip()]

    # Optional, and deliberately so. ``main.py`` builds the application at import
    # time (``app = create_app()``), so a required field would make
    # ``import app.main`` fail on any machine without a database configured —
    # including every unit test and the pre-commit hook that runs them. The
    # engine factory raises ``ConfigurationError`` at the point of use instead,
    # which is where a missing DSN is actually actionable.
    #
    # ``SecretStr`` because a DSN carries a password: ``repr`` and any log line
    # render it as ``**********``. Read the value with ``.get_secret_value()``,
    # and only inside ``infra/``.
    database_url: SecretStr | None = Field(default=None, validation_alias=env_key("database_url"))

    #: The longest one statement from this service may run before Postgres
    #: cancels it. Server-side, so a stuck query frees its connection and locks
    #: instead of holding them until the client gives up. Generous because the
    #: scheduled jobs share the engine; migrations have their own.
    database_statement_timeout_seconds: int = Field(
        default=60, ge=1, le=3600, validation_alias=env_key("database_statement_timeout_seconds")
    )

    #: **The connection budget** (ADR 0005). Supabase's session pooler allows 15
    #: clients by default and refuses the next, so requests and scheduled jobs
    #: each get a fixed share: `size` kept open, `overflow` more in a burst.
    #: The defaults add up to 12, leaving 3 for migrations and scripts. Raise
    #: the pooler's limit in Supabase before raising these.
    database_pool_size: int = Field(
        default=4, ge=1, le=100, validation_alias=env_key("database_pool_size")
    )
    database_pool_overflow: int = Field(
        default=4, ge=0, le=100, validation_alias=env_key("database_pool_overflow")
    )
    #: How long a request waits for a connection before it is told to try again.
    database_pool_wait_seconds: int = Field(
        default=5, ge=1, le=60, validation_alias=env_key("database_pool_wait_seconds")
    )
    job_database_pool_size: int = Field(
        default=2, ge=1, le=100, validation_alias=env_key("job_database_pool_size")
    )
    job_database_pool_overflow: int = Field(
        default=2, ge=0, le=100, validation_alias=env_key("job_database_pool_overflow")
    )

    # The Bubble Data API, used to extract the legacy snapshot. Both optional for
    # the same reason as ``database_url``: the application imports on machines
    # that will never run an extract, and the script raises at the point of use.
    #
    # The URL carries the environment in its path — ``/version-test/`` is the dev
    # app and its absence is production — so it is configuration rather than a
    # constant. Trailing slashes are stripped by the adapter.
    bubble_api_url: str | None = Field(default=None, validation_alias=env_key("bubble_api_url"))
    bubble_api_token: SecretStr | None = Field(
        default=None, validation_alias=env_key("bubble_api_token")
    )

    # Supabase. Optional for the same reason as the others: importing the
    # application must not require credentials that only some code paths need,
    # and the point of use raises `ConfigurationError` with something actionable.
    #
    # Projects differ on signing: newer ones sign asymmetrically and publish a
    # JWKS, older ones use a shared HS256 secret. Set whichever the dashboard
    # shows; the verifier prefers the JWKS when both are present.
    supabase_url: str | None = Field(default=None, validation_alias=env_key("supabase_url"))
    supabase_jwks_url: str | None = Field(
        default=None, validation_alias=env_key("supabase_jwks_url")
    )
    supabase_jwt_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("supabase_jwt_secret")
    )
    # Bypasses RLS and can create or delete users. Never the anon key, never sent
    # to a browser, and used only by the provisioning CLI.
    supabase_service_role_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("supabase_service_role_key")
    )

    #: Daily's REST key, which mints rooms and the tokens that open them.
    #:
    #: ``SecretStr`` and absent by default. Unset means `NullRooms`, so a
    #: deployment with no key still books sessions — it just cannot give them
    #: anywhere to meet, which is the state every environment is in until an
    #: operator sets this.
    daily_api_key: SecretStr | None = Field(default=None, validation_alias=env_key("daily_api_key"))
    #: The base64 HMAC secret Daily signs its webhooks with (#382): the whole
    #: authorization of `POST /callbacks/daily`, which records who was in a
    #: room. Unset refuses every delivery rather than accepting them unchecked.
    daily_webhook_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("daily_webhook_secret")
    )
    #: Loops' transactional key (ADR 0025). Carries every message this service
    #: sends; the Supabase auth code goes through Emailit's SMTP, configured in
    #: the Supabase console rather than here.
    #:
    #: Unset means `NullNotifier`: the outbox still fills and drains, and each
    #: message is marked **sent** without leaving the process — the platform
    #: chose not to send it. Production refuses to start without it
    #: (`production_gaps`).
    loops_api_key: SecretStr | None = Field(default=None, validation_alias=env_key("loops_api_key"))

    #: Emailit's key, for marketing audiences and non-core service mail (ADR
    #: 0025, 2026-12-02 amendment). Needs Emailit's `full` scope. Unset means
    #: `NullAudiences`: nothing is sent to Emailit.
    emailit_api_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("emailit_api_key")
    )
    #: Emailit's API root, path included. Blank falls back to the default.
    emailit_api_base: str | None = Field(
        default=EMAILIT_API, validation_alias=env_key("emailit_api_base")
    )
    #: Every member mirrored as an Emailit contact (decision 377). **Off by
    #: default**, and off nothing is queued. On, the key and both audiences are
    #: required (`member_sync_gaps`).
    emailit_member_sync_enabled: bool = Field(
        default=False, validation_alias=env_key("emailit_member_sync_enabled")
    )
    #: The audiences of members who finished onboarding and who have not.
    #: **This environment's own**: staging and production share one workspace.
    emailit_member_audience_complete_id: str | None = Field(
        default=None, validation_alias=env_key("emailit_member_audience_complete_id")
    )
    emailit_member_audience_incomplete_id: str | None = Field(
        default=None, validation_alias=env_key("emailit_member_audience_incomplete_id")
    )
    #: **When lifecycle emails start** (decision 380): members whose account
    #: was created at or after this moment carry milestone tags, which start
    #: Emailit's series; earlier members never do. **Unset is off.** An ISO
    #: timestamp with its offset (``2027-01-05T00:00:00+01:00``).
    emailit_lifecycle_from: AwareDatetime | None = Field(
        default=None, validation_alias=env_key("emailit_lifecycle_from")
    )
    #: Verifies Emailit's webhook deliveries (decision 381): the full
    #: ``whsec_`` string Emailit shows once. Unset refuses every delivery. **The
    #: lifecycle series cannot start without it** (`member_sync_gaps`): it is
    #: how one unsubscribe stops all marketing.
    emailit_webhook_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("emailit_webhook_secret")
    )
    #: **Outside production, the only addresses a shared platform is sent**
    #: (decision 378): Emailit and Loops are one workspace and one team for
    #: staging and production, so anyone else is skipped, never sent. Exact
    #: addresses, comma-separated or JSON; ``a@x.com`` also lets every
    #: ``a+tag@x.com`` through (an entry with a ``+`` only itself); no
    #: wildcard. Ignored in production.
    nonprod_allowed_recipients: Annotated[list[EmailStr], NoDecode] = Field(
        default_factory=list, validation_alias=env_key("nonprod_allowed_recipients")
    )

    #: The platform's own Google account, which creates every session's calendar
    #: event and invites both parties as guests.
    #:
    #: **Not a per-mentor grant**, and that distinction already cost one wrong
    #: belief: `meetings.py` claimed the adapter needed `calendar_connections`
    #: and it never did. That table records a mentor's `calendar.freebusy`
    #: grant, which buys *conflict detection* — a later, separate piece of work.
    #:
    #: Three values, because a refresh token is useless without the client that
    #: minted it. Any of them unset means `NullCalendar`, so a deployment with
    #: none still books sessions and simply writes no event.
    google_oauth_client_id: str | None = Field(
        default=None, validation_alias=env_key("google_oauth_client_id")
    )
    google_oauth_client_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("google_oauth_client_secret")
    )
    google_calendar_refresh_token: SecretStr | None = Field(
        default=None, validation_alias=env_key("google_calendar_refresh_token")
    )

    #: Which calendar on that account. `primary` is the account's own, which is
    #: what the spike measured; a secondary calendar id works too and keeps
    #: session events out of whatever else that account holds.
    google_calendar_id: str = Field(
        default="primary", validation_alias=env_key("google_calendar_id")
    )
    #: QStash's publish token, and the keys it signs callbacks with.
    #:
    #: Unset means `NullScheduler`: bookings still work, deadlines still pass,
    #: and the expiry sweep still frees the slot — the mentor is simply never
    #: nudged. Nothing else degrades.
    qstash_token: SecretStr | None = Field(default=None, validation_alias=env_key("qstash_token"))

    #: **Which QStash region answers.** `qstash.upstash.io` reads like a global
    #: endpoint and is not — it is `eu-central-1`, and `us-east-1` is reached at
    #: `https://qstash-us-east-1.upstash.io`.
    #:
    #: **A wrong region fails as `404`, not `401`**, with the region named in the
    #: body. That points whoever is debugging at the path rather than the
    #: configuration, which is exactly the wrong place to look, and is why this is
    #: configuration rather than a constant in each client.
    #:
    #: The token *and both signing keys* are region-scoped too, and the console
    #: issues them per region. Moving region means moving all four together —
    #: changing this alone leaves reconciliation working and every callback
    #: failing verification, which surfaces only when a job first fires.
    qstash_url: str = Field(default=QSTASH_EU, validation_alias=env_key("qstash_url"))

    @field_validator("qstash_url", mode="after")
    @classmethod
    def _trim_qstash_url(cls, value: str) -> str:
        """Normalise the origin, treating blank as unset.

        **Blank falls back to the default, because blank is how "unset" arrives.**
        A GitHub Actions `${{ vars.X }}` renders as an empty string when the
        variable does not exist, and a `.env` line left as `QSTASH_URL=` is the
        same. Taking those literally builds a *relative* URL — `/v2/publish` —
        which fails at request time with a host error naming nothing, and would
        break the EU deployments this field was added to leave untouched.

        **Only a genuinely blank value counts as unset.** `"/"` is not blank —
        stripping trailing slashes *before* checking would make it empty and
        silently fall back to the default, masking a real misconfiguration as if
        nothing had been set. `urlsplit` runs on the original value, so blankness
        is decided before anything is trimmed away.

        A trailing slash is dropped so the clients can append their own path: a
        pasted console URL carries one, and `https://host/` + `/v2/publish` is a
        doubled slash — a `404` wearing the same face as the wrong-region `404`
        this field exists to prevent. A configured *path* is refused outright
        rather than silently kept, for the same reason: `https://host/v2` plus a
        client's own `/v2/publish` doubles into `/v2/v2/publish`, a `404` with
        the same wrong-path face.
        """
        stripped = value.strip()
        if not stripped:
            return QSTASH_EU
        parsed = urlsplit(stripped)
        # **A missing scheme is the silent one.** `qstash-us-east-1.upstash.io`
        # looks right in a console and builds a *relative* URL, so every publish
        # raises `UnsupportedProtocol` — and `session_writer` catches
        # `SchedulerError` and logs it at INFO, so reminders simply stop being
        # scheduled with nothing saying so. That is the exact failure this field
        # exists to prevent, so it is refused at startup instead. Checking the
        # *parsed* scheme and host — not a string prefix on a value already
        # trimmed — is what keeps the error naming what the operator actually
        # typed rather than a mangled remainder of it.
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"QSTASH_URL must be an origin like https://host, got {value!r}")
        if parsed.path not in ("", "/"):
            raise ValueError(
                f"QSTASH_URL must carry no path — clients append their own "
                f"(e.g. /v2/publish); got {value!r}"
            )
        return f"{parsed.scheme}://{parsed.netloc}"

    #: **Two keys, because QStash rotates them.** Both are tried, so a rotation
    #: does not drop callbacks in the window where the old and the new are each
    #: live. Configuring only the current one is legal, and is what a deployment
    #: that has never rotated looks like.
    qstash_current_signing_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("qstash_current_signing_key")
    )
    qstash_next_signing_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("qstash_next_signing_key")
    )

    #: **The front end's proxy secret** (#426, decision 304). Set, every request
    #: under `/api/` must carry it in `X-EduFurther-Proxy-Secret` or is `403`,
    #: except the signature-checked callbacks and jobs. Unset, nothing is locked:
    #: set it on Vercel first, then here. The next value is accepted too, so a
    #: rotation never refuses the proxy.
    edge_proxy_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("edge_proxy_secret")
    )
    edge_proxy_next_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("edge_proxy_next_secret")
    )

    @field_validator("edge_proxy_secret", "edge_proxy_next_secret")
    @classmethod
    def a_strong_secret(cls, value: SecretStr | None, info: ValidationInfo) -> SecretStr | None:
        """Blank is unset. Otherwise the value stops the app at start-up unless it
        is at least 32 visible ASCII characters: a short secret is a lock anyone
        can open, and a pasted space, newline or non-ASCII letter would never
        equal the header the proxy sends, refusing every request."""
        if value is None or not value.get_secret_value().strip():
            return None
        if not _PROXY_SECRET.fullmatch(value.get_secret_value()):
            raise ValueError(
                f"{info.field_name} must be at least {EDGE_PROXY_SECRET_MIN_LENGTH} "
                "visible ASCII characters, with no spaces"
            )
        return value

    def edge_proxy_secrets(self) -> tuple[str, ...]:
        """Every proxy secret accepted now, current first; empty means unlocked."""
        return tuple(
            s.get_secret_value()
            for s in (self.edge_proxy_secret, self.edge_proxy_next_secret)
            if s is not None
        )

    #: Environment-scoped operational changes. Only ``cron`` and ``enabled``
    #: are accepted later by the manifest resolver; delivery policy stays in git.
    qstash_schedule_overrides: Annotated[dict[str, dict[str, object]], NoDecode] = Field(
        default_factory=dict, validation_alias=env_key("qstash_schedule_overrides")
    )

    @field_validator("qstash_schedule_overrides", mode="before")
    @classmethod
    def accept_schedule_override_json(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        parsed = json.loads(value)
        if not isinstance(parsed, dict):
            raise ValueError("QSTASH_SCHEDULE_OVERRIDES must be a JSON object")
        return parsed

    #: The Cloud project a **mentor** consents through.
    #:
    #: **A different client from the one above** (ADR 0012): sign-in and
    #: calendar live in separate Cloud projects, and the platform account's own
    #: `calendar.app.created` grant is configuration rather than consent.
    #: Sharing one client would put both asks on one consent screen, which is
    #: the opposite of the narrow ask that record exists to protect — a mentor
    #: is asked for one thing, *"View your availability in your calendars."*
    google_calendar_client_id: str | None = Field(
        default=None, validation_alias=env_key("google_calendar_client_id")
    )
    google_calendar_client_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("google_calendar_client_secret")
    )

    #: A Fernet key. Seals stored refresh tokens and the OAuth `state`.
    #:
    #: **Unset means a mentor cannot connect at all**, which is the right
    #: failure: the alternative is storing somebody's credential in the clear
    #: because an operator forgot a variable, and that is not a state worth
    #: being able to reach.
    #:
    #: Generate one with::
    #:
    #:     python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    calendar_token_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("calendar_token_key")
    )

    #: Where this service is reachable from outside. **Ours to state rather
    #: than derive**: a service behind a proxy cannot see the URL the caller
    #: used, and both consumers of this value are matched byte-for-byte by
    #: somebody else — Google compares the redirect against what an operator
    #: registered in the Cloud Console, and QStash signs its callbacks with
    #: their destination in them. A derived value that is subtly wrong fails
    #: with a message about signatures or redirects rather than about
    #: configuration.
    #:
    #: Register `{PUBLIC_BASE_URL}/api/v1/callbacks/google/calendar` as the
    #: authorised redirect on the mentor-facing Cloud client.
    public_base_url: str | None = Field(default=None, validation_alias=env_key("public_base_url"))

    #: Where the **front-end** lives, for links inside messages.
    #:
    #: **Not `public_base_url`**, which is this service's own origin — Google's
    #: redirect and QStash's callback destination. A link in an email built from
    #: that one would send a mentor to the API. The two look interchangeable and
    #: are not, which is why they are documented against each other.
    #:
    #: Unset means any message declaring a link fails rather than sending a
    #: broken one, which is the same bargain every other value here strikes.
    app_base_url: str | None = Field(default=None, validation_alias=env_key("app_base_url"))

    # Where re-hosted profile images live. A plain name, not a secret: it appears
    # in every public image URL. The bucket is created once by an operator in the
    # dashboard, not by the migration script — see `infra/storage/supabase.py`.
    supabase_storage_bucket: str = Field(
        default="profile-images", validation_alias=env_key("supabase_storage_bucket")
    )

    # ------------------------------------------------------------------
    # Intake files — what a mentee uploads to answer a `file_upload` question
    #
    # **A second, PRIVATE bucket**, never the profile-images one: that bucket is
    # public, and a CV is personal data. Created once in the dashboard as a
    # private bucket. Unset means the upload endpoint refuses as misconfigured,
    # so the feature ships inert until an operator has made the bucket.
    # **Message files share it** (decision 302), under `messages/`, with the
    # same size limit, unused hours and hourly count (counted apart).
    supabase_intake_bucket: str | None = Field(
        default=None, validation_alias=env_key("supabase_intake_bucket")
    )
    #: The largest file accepted, in bytes. 5 MB unless configured otherwise.
    intake_file_max_bytes: int = Field(
        default=5 * MIB,
        ge=1,
        le=INTAKE_FILE_CEILING,
        validation_alias=env_key("intake_file_max_bytes"),
    )
    #: Days after upload an intake file is deleted. **Empty keeps it
    #: indefinitely**, which is the default until the owner sets a period.
    intake_file_retention_days: int | None = Field(
        default=None, ge=1, validation_alias=env_key("intake_file_retention_days")
    )
    #: Hours an upload may wait unlinked to any booking before the sweep
    #: deletes it — a mentee who uploaded and then never booked. A message
    #: file never sent waits the same.
    intake_file_unused_hours: int = Field(
        default=24, ge=1, le=720, validation_alias=env_key("intake_file_unused_hours")
    )
    #: Intake uploads one person may make in any hour (#281); the next is a
    #: `429` with `Retry-After`. Bounds request rate, which the cap on unused
    #: uploads does not: upload, book, upload again. Message files have their
    #: own count against the same number (decision 302).
    intake_uploads_per_hour: int = Field(
        default=10, ge=1, le=1000, validation_alias=env_key("intake_uploads_per_hour")
    )

    #: Admins previewing the app as a user, read only (decision 309). **Off by
    #: default**, and off every preview endpoint answers `404` and `/me` says
    #: `can_preview_as_user: false`.
    preview_as_user_enabled: bool = Field(
        default=False, validation_alias=env_key("preview_as_user_enabled")
    )

    #: The admin Analytics page (PRD 31, decision 324). **Off by default**, and
    #: off every `/admin/analytics` route answers `404`.
    admin_analytics_enabled: bool = Field(
        default=False, validation_alias=env_key("admin_analytics_enabled")
    )

    #: Lets `scripts/e2e_session.py` sign in as a seeded E2E account on staging
    #: (docs/e2e). Read by that script only, never by the running app; off by
    #: default, and the script refuses production whatever this says.
    e2e_allow: bool = Field(default=False, validation_alias=env_key("e2e_allow"))
    #: The Supabase project ref E2E sessions may be made in, set by the
    #: operator. `SUPABASE_URL` must name exactly this project, or the script
    #: refuses; the ref itself is never written in the repository.
    e2e_supabase_project: str | None = Field(
        default=None, validation_alias=env_key("e2e_supabase_project")
    )

    #: The writing assistant (Onboarding v5 B7, decision 267): drafting or
    #: improving a bio through the EduFurther AI Router. **Off by default**, and
    #: off answers `503` without calling or counting anything. On needs the
    #: router's base URL and this service's private key (`production_gaps`).
    writing_assist_enabled: bool = Field(
        default=False, validation_alias=env_key("writing_assist_enabled")
    )
    #: Calls one user may make per field in any 24 hours; the next is a `429`.
    writing_assist_daily_limit: int = Field(
        default=10, ge=1, le=1000, validation_alias=env_key("writing_assist_daily_limit")
    )
    #: The silent mentee bio draft (Onboarding v5 B6, decision 269): a mentee's
    #: first completion queues one QStash callback that drafts `about_me` from
    #: their answers while it is still empty. **Off by default**; it also needs
    #: the writing assistant on and configured, and queues nothing otherwise.
    mentee_bio_draft_enabled: bool = Field(
        default=False, validation_alias=env_key("mentee_bio_draft_enabled")
    )
    #: The router's base URL, without the `/api/v1/...` path.
    ai_router_url: str | None = Field(default=None, validation_alias=env_key("ai_router_url"))
    #: The RS256 private key this service signs each router call with, as PEM.
    #: Only its public half is registered in the router's `SERVICE_CALLERS`.
    #: Escaped `\n` sequences are read as line breaks, the form a one-line
    #: variable takes.
    ai_router_private_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("ai_router_private_key")
    )
    #: The key's id, sent as the token's `kid`; bumped on every rotation.
    ai_router_key_id: str = Field(
        default="edufurther-platform-2026", validation_alias=env_key("ai_router_key_id")
    )

    #: Mux, which hosts recorded videos (`infra.clients.video_host`). **All five
    #: or none**: unset, `NullVideoHost` uploads nothing and verifies no webhook;
    #: half set refuses to start (`mux_all_or_none`). The API token pair comes
    #: from Mux's Settings -> Access Tokens.
    mux_token_id: str | None = Field(default=None, validation_alias=env_key("mux_token_id"))
    mux_token_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("mux_token_secret")
    )
    #: The webhook endpoint's signing secret: the whole authorization of a Mux
    #: delivery, which says a video is ready to play.
    mux_webhook_secret: SecretStr | None = Field(
        default=None, validation_alias=env_key("mux_webhook_secret")
    )
    #: The signing key that signs playback tokens: its id, sent as `kid`, and
    #: its private half **as Mux gives it**, a base64-encoded PEM.
    mux_signing_key_id: str | None = Field(
        default=None, validation_alias=env_key("mux_signing_key_id")
    )
    mux_signing_private_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("mux_signing_private_key")
    )

    #: Mentors see their thank-you videos (decision 373). **Off by default**,
    #: and off `GET /me/thank-you` answers `404` to everyone. On, production
    #: also needs Mux (`production_gaps`); the team video is optional.
    thank_you_reveal_enabled: bool = Field(
        default=False, validation_alias=env_key("thank_you_reveal_enabled")
    )
    #: Mentors' wrap letters (decision 379), every ``mentor_letter`` edition
    #: at once. **Off by default**: off, every letter route answers `404` and
    #: `/current` lists no letter edition. Each edition also has its own
    #: `enabled` switch. The Platform wrap has its own switch, below.
    mentor_wrap_enabled: bool = Field(
        default=False, validation_alias=env_key("mentor_wrap_enabled")
    )
    #: The Platform wrap (decision 379), every ``platform`` edition at once, in
    #: the app and on its public link. **Off by default**: off, its routes
    #: answer `404` and `/current` lists no platform edition. Apart from
    #: `mentor_wrap_enabled` so either wrap can be stopped alone (owner, 11 Dec).
    platform_wrap_enabled: bool = Field(
        default=False, validation_alias=env_key("platform_wrap_enabled")
    )
    #: The team's own thank-you video on Mux, a **signed** playback id.
    #: Optional (owner, 2026-12-20): unset, the reveal shows the mentees' clips
    #: alone and `team_video` is `null`.
    thank_you_team_playback_id: str | None = Field(
        default=None, validation_alias=env_key("thank_you_team_playback_id")
    )
    #: Who is emailed when a thank-you clip is ready to review (decision 372):
    #: comma-separated addresses, each an admin account with a live grant (an
    #: address that is not one is skipped and counted in the log). Blank sends
    #: nothing. Not every admin: marketing reviews the clips.
    thank_you_review_emails: Annotated[list[EmailStr], NoDecode] = Field(
        default_factory=list, validation_alias=env_key("thank_you_review_emails")
    )
    #: The thank-you campaign's Emailit audience (``aud_...``, decision 372):
    #: where the seed subscribes each mentee, and whose opt-outs an admin's
    #: reminder honours. Unset, reminders answer `503`.
    thank_you_audience_id: str | None = Field(
        default=None, validation_alias=env_key("thank_you_audience_id")
    )
    #: The last day the seeded thank-you links work, through its end in UTC
    #: (``YYYY-MM-DD``): the seed's ``--expires`` when that flag is not given.
    #: **No built-in default**: unset, ``--apply`` refuses, since a stale date
    #: would send live links that die early.
    thank_you_expires_on: dt.date | None = Field(
        default=None, validation_alias=env_key("thank_you_expires_on")
    )

    @field_validator(
        "mux_token_id",
        "mux_token_secret",
        "mux_webhook_secret",
        "mux_signing_key_id",
        "mux_signing_private_key",
        mode="before",
    )
    @classmethod
    def mux_blank_means_unset(cls, value: object) -> object:
        """A cleared variable is unset: an HMAC under an empty secret is one any
        caller can compute."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def mux_all_or_none(self) -> Settings:
        """Mux's five settings together, and the signing key in Mux's own form.

        Half a configuration would upload videos nobody could play, or accept
        uploads whose ready webhook nothing could verify.
        """
        values = (
            self.mux_token_id,
            self.mux_token_secret,
            self.mux_webhook_secret,
            self.mux_signing_key_id,
            self.mux_signing_private_key,
        )
        if all(value is None for value in values):
            return self
        private_key = self.mux_signing_private_key
        if private_key is None or any(value is None for value in values):
            raise ValueError(
                "MUX_TOKEN_ID, MUX_TOKEN_SECRET, MUX_WEBHOOK_SECRET, MUX_SIGNING_KEY_ID "
                "and MUX_SIGNING_PRIVATE_KEY go together"
            )
        try:
            pem = base64.b64decode(private_key.get_secret_value(), validate=True)
        except binascii.Error, ValueError:
            pem = b""
        if not pem.startswith(b"-----BEGIN"):
            raise ValueError("MUX_SIGNING_PRIVATE_KEY must be the base64-encoded PEM Mux gives")
        return self

    #: Web Push's VAPID key pair (RFC 8292, #386): the public half as the
    #: browser takes it (base64url, an uncompressed P-256 point), the private
    #: half as the raw 32-byte scalar in base64url. **All three or none**: unset,
    #: `GET /push/config` answers `503` and the app offers no opt-in. Rotating
    #: the pair orphans every subscription, which browsers re-make on the next
    #: opt-in.
    vapid_public_key: str | None = Field(default=None, validation_alias=env_key("vapid_public_key"))
    vapid_private_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("vapid_private_key")
    )
    #: Who a push service contacts about our pushes: `mailto:` or `https:`.
    vapid_subject: str | None = Field(default=None, validation_alias=env_key("vapid_subject"))

    #: Product analytics (PRD 30): outcome events queued in the outbox and sent
    #: by the hourly settlement. **Off by default**, and off nothing is sent;
    #: on, the app refuses to start without the host and project token
    #: (`analytics_gaps`).
    analytics_enabled: bool = Field(default=False, validation_alias=env_key("analytics_enabled"))
    #: The vendor's ingestion origin, such as its US or EU host. No default: the
    #: region is the owner's choice.
    analytics_host: str | None = Field(default=None, validation_alias=env_key("analytics_host"))
    #: The project's public ingestion token. Public by design (the browser
    #: sends it too), so not a `SecretStr`.
    analytics_project_token: str | None = Field(
        default=None, validation_alias=env_key("analytics_project_token")
    )
    #: A private API key, for erasing a person and reading results.
    analytics_api_key: SecretStr | None = Field(
        default=None, validation_alias=env_key("analytics_api_key")
    )
    #: The vendor's private API origin (`https://us.posthog.com`), which is not
    #: the ingestion host: erasing a person is a private endpoint.
    analytics_api_host: str | None = Field(
        default=None, validation_alias=env_key("analytics_api_host")
    )
    #: The project's numeric id, which the private API's paths carry.
    analytics_project_id: str | None = Field(
        default=None, validation_alias=env_key("analytics_project_id")
    )
    #: Unhandled request errors also go to PostHog's error tracking, beside
    #: Sentry, for the trial (decision 339). Off by default; on, it reports
    #: only while analytics itself is on and configured (`analytics_sink_for`).
    analytics_errors_enabled: bool = Field(
        default=False, validation_alias=env_key("analytics_errors_enabled")
    )

    #: How many Google free/busy calls one worker process makes in any minute,
    #: for every caller together (decision 242). The public `/slots` read can
    #: call Google per request; past this, a read answers from declared hours as
    #: in a Google outage. Per process: N workers or instances, N times this.
    free_busy_calls_per_minute: int = Field(
        default=300, ge=1, le=100_000, validation_alias=env_key("free_busy_calls_per_minute")
    )
    #: How many profile link visits and shares one worker process stores in any
    #: minute, every caller together (decision 347). Past it, an event is
    #: dropped and still answered `204`. Per process, like the free/busy budget.
    link_events_per_minute: int = Field(
        default=600, ge=1, le=100_000, validation_alias=env_key("link_events_per_minute")
    )
    #: How many public Platform wrap pages (`/api/v1/wraps/public/{year}`) one
    #: worker process builds in any minute, every caller together (decision
    #: 379): a page it keeps for five minutes spends none. Every read, kept or
    #: not, also spends a budget ten times this before it touches the database.
    #: Past either the read is `429` with `Retry-After`. Per process, like the
    #: link events budget.
    platform_wrap_public_per_minute: int = Field(
        default=120,
        ge=1,
        le=100_000,
        validation_alias=env_key("platform_wrap_public_per_minute"),
    )
    #: Reviews the public site must not quote (PRD 36): comma-separated review
    #: ids. Each stays published on its mentor's profile.
    site_review_hidden_ids: Annotated[list[UUID], NoDecode] = Field(
        default_factory=list, validation_alias=env_key("site_review_hidden_ids")
    )
    #: The public site's forms (PRD 36). Off, `POST /site/requests` is a `404`;
    #: on, the app refuses to start without every inbox and a template
    #: (`site_requests_gaps`).
    site_requests_enabled: bool = Field(
        default=False, validation_alias=env_key("site_requests_enabled")
    )
    #: Who reads a partner form, a nomination, and a paid-interest form.
    partnerships_inbox: EmailStr | None = Field(
        default=None, validation_alias=env_key("partnerships_inbox")
    )
    nominations_inbox: EmailStr | None = Field(
        default=None, validation_alias=env_key("nominations_inbox")
    )
    support_inbox: EmailStr | None = Field(default=None, validation_alias=env_key("support_inbox"))

    @field_validator(
        "supabase_intake_bucket",
        "intake_file_retention_days",
        "sentry_dsn",
        "log_format",
        "railway_git_commit_sha",
        "ai_router_url",
        "ai_router_private_key",
        "vapid_public_key",
        "vapid_private_key",
        "vapid_subject",
        "analytics_host",
        "analytics_project_token",
        "analytics_api_key",
        "analytics_api_host",
        "analytics_project_id",
        "emailit_api_base",
        "emailit_member_audience_complete_id",
        "emailit_member_audience_incomplete_id",
        "emailit_lifecycle_from",
        "emailit_webhook_secret",
        "thank_you_team_playback_id",
        "thank_you_audience_id",
        "thank_you_expires_on",
        "partnerships_inbox",
        "nominations_inbox",
        "support_inbox",
        mode="before",
    )
    @classmethod
    def blank_means_unset(cls, value: object) -> object:
        """An empty variable is "not set", not a zero or an empty name.

        A deployment dashboard leaves a cleared variable as `""`, and retention
        read as `0` days would delete every file on the next sweep.
        """
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("ai_router_private_key", mode="after")
    @classmethod
    def a_multiline_pem(cls, value: SecretStr | None) -> SecretStr | None:
        """Escaped line breaks as real ones: a one-line variable holds a PEM so."""
        if value is None:
            return None
        return SecretStr(value.get_secret_value().replace(r"\n", "\n"))

    @model_validator(mode="after")
    def credit_levels_never_decrease(self) -> Settings:
        """Each credit level pays at least the one below it (decision 308).

        A higher level that paid less would make inviting a friend, or
        attending, *cost* credits, and the mid-month top-up would owe nothing at
        the moment somebody earned more.
        """
        if not (
            self.credit_starter_grant
            <= self.credit_referral_unlock_grant
            <= self.credit_monthly_allowance
        ):
            raise ValueError(
                "credit levels must not decrease: CREDIT_STARTER_GRANT <= "
                "CREDIT_REFERRAL_UNLOCK_GRANT <= CREDIT_MONTHLY_ALLOWANCE"
            )
        return self

    @property
    def push_configured(self) -> bool:
        """Whether Web Push can be offered: the validator makes it all or none."""
        return self.vapid_public_key is not None

    @model_validator(mode="after")
    def vapid_all_or_none(self) -> Settings:
        """Web Push's three settings together, each in the shape it must have.

        Half a configuration, or a public key from another pair, would publish
        a key the server cannot sign for, and every subscription made against
        it would be dead on arrival.
        """
        public_key, private_key, subject = (
            self.vapid_public_key,
            self.vapid_private_key,
            self.vapid_subject,
        )
        if public_key is None and private_key is None and subject is None:
            return self
        if public_key is None or private_key is None or subject is None:
            raise ValueError("VAPID_PUBLIC_KEY, VAPID_PRIVATE_KEY and VAPID_SUBJECT go together")
        public = base64url_bytes(public_key)
        if public is None or len(public) != VAPID_PUBLIC_KEY_BYTES or public[0] != 0x04:
            raise ValueError("VAPID_PUBLIC_KEY must be an uncompressed P-256 point in base64url")
        private = base64url_bytes(private_key.get_secret_value())
        if private is None or len(private) != VAPID_PRIVATE_KEY_BYTES:
            raise ValueError("VAPID_PRIVATE_KEY must be a raw 32-byte key in base64url")
        if _vapid_public_half(private) != public:
            raise ValueError("VAPID_PUBLIC_KEY is not the public half of VAPID_PRIVATE_KEY")
        if not subject.startswith(("mailto:", "https://")):
            raise ValueError("VAPID_SUBJECT must be a mailto: or https:// URL")
        return self

    @model_validator(mode="after")
    def default_window_within_max(self) -> Settings:
        """A default the maximum would clamp is a misconfiguration, not a value."""
        if self.default_booking_window_days > self.max_booking_window_days:
            raise ValueError("DEFAULT_BOOKING_WINDOW_DAYS must not exceed MAX_BOOKING_WINDOW_DAYS")
        return self

    @model_validator(mode="after")
    def reject_stale_and_unknown_prefixed_variables(self) -> Settings:
        """Fail startup on an ``EDUFURTHER_`` variable that no longer means anything.

        Two distinct failures, and the messages are different because the fixes
        are different.

        **A stale key.** ``EDUFURTHER_SUPABASE_URL`` was correct until the prefix
        was dropped. pydantic-settings silently ignores a variable matching no
        field, so a deployed environment still holding one would start *healthy
        with nothing configured* — a service that runs, passes its health check,
        and cannot reach Supabase. This is the failure this guard exists for, and
        the message names the replacement so the operator does not have to read
        the source to find it.

        **An unknown key.** Anything else beginning with ``EDUFURTHER_`` is a
        misspelling of one of the two prefixed fields. Narrower than before, and
        the module docstring says why.
        """
        fields = type(self).model_fields
        stale = {
            f"{ENV_PREFIX}{name}".upper(): env_key(name)
            for name in fields
            if name not in PREFIXED_FIELDS
        }
        live = {env_key(name) for name in fields}

        present = {name.upper() for name in os.environ}

        if outdated := sorted(present & stale.keys()):
            renames = ", ".join(f"{old} -> {stale[old]}" for old in outdated)
            raise ValueError(
                f"These environment variables use the old prefixed names: {renames}. "
                "The prefix now applies only to "
                f"{', '.join(sorted(env_key(f) for f in PREFIXED_FIELDS))}. "
                "Rename them; leaving them set would start this process with the "
                "affected settings unconfigured."
            )

        if unknown := sorted(
            name for name in present if name.startswith(ENV_PREFIX) and name not in live
        ):
            raise ValueError(
                f"Unrecognised {ENV_PREFIX} variable(s): {', '.join(unknown)}. "
                f"Only {', '.join(sorted(env_key(f) for f in PREFIXED_FIELDS))} "
                "carry the prefix; everything else is unprefixed."
            )
        return self

    @model_validator(mode="after")
    def refuse_a_mixed_set_of_supabase_credentials(self) -> Settings:
        """Every Supabase value must name the same project.

        **The failure this prevents has no undo.** These are separate strings
        describing two halves of one environment — which database rows go to, and
        which project's auth accounts get created. Switching environment means
        editing all of them, and editing all but one is not an error anything
        reports: ``provision_auth.py --link-migrated`` reads users out of one
        project's database and creates real accounts in another's, then prints
        ``created 43 … failed 0``, because from the loader's view nothing failed.

        **Deliberately narrow.** A value takes part only if a project ref can be
        read out of it, so anything not Supabase-shaped is ignored rather than
        guessed at. A ``localhost`` DSN beside a real ``SUPABASE_URL`` is the
        ordinary development state here — Docker for the database, the shared
        project for auth — and refusing it would fail this repository's own suite,
        which is the pressure that turns a guard into a formality.

        **Not complete cover, and not to be read as it.** A variable that is
        absent cannot disagree with anything: leave one exported from a previous
        environment and omit it from the next file, and the stale value wins
        silently. Replacing an env file whole is what prevents that; this catches
        the case where both are present and disagree.
        """
        found: dict[str, str] = {}
        for name, raw in (
            ("DATABASE_URL", self.database_url),
            ("SUPABASE_URL", self.supabase_url),
            ("SUPABASE_JWKS_URL", self.supabase_jwks_url),
        ):
            value = raw.get_secret_value() if isinstance(raw, SecretStr) else raw
            if value and (ref := supabase_project_ref(value)):
                found[name] = ref

        if len(set(found.values())) > 1:
            named = ", ".join(f"{name} names {ref}" for name, ref in sorted(found.items()))
            raise ValueError(
                f"These settings name different Supabase projects: {named}. "
                "They are one environment and must be set together — replace the "
                "whole env file rather than a variable at a time."
            )
        return self


#: What a production web process may not start without (owner, 2026-10-12).
#: Each one unset either swaps in a null adapter that degrades without an
#: error, or fails a shipped feature on its first request.
PRODUCTION_REQUIRED = (
    "database_url",
    "supabase_url",
    "loops_api_key",
    "daily_api_key",
    "daily_webhook_secret",
    "qstash_token",
    "qstash_current_signing_key",
    "public_base_url",
    "app_base_url",
    "google_oauth_client_id",
    "google_oauth_client_secret",
    "google_calendar_refresh_token",
    "google_calendar_client_id",
    "google_calendar_client_secret",
    "calendar_token_key",
    "supabase_intake_bucket",
    # Production reports its errors (owner, 2026-10-12; ADR 0030).
    "sentry_dsn",
    # Unset, anyone can call Railway directly and skip the edge limits (#426).
    "edge_proxy_secret",
)


#: What production needs once `WRITING_ASSIST_ENABLED` is on (decision 267).
WRITING_ASSIST_REQUIRED = ("ai_router_url", "ai_router_private_key")

#: What production needs once `THANK_YOU_REVEAL_ENABLED` is on (decision 373):
#: Mux to sign the videos (its five settings are all or none). The team video
#: is optional.
THANK_YOU_REVEAL_REQUIRED = ("mux_token_id",)


#: What analytics needs once `ANALYTICS_ENABLED` is on, in every environment.
ANALYTICS_REQUIRED = ("analytics_host", "analytics_project_token")

#: What erasing a purged account's person needs besides (PRD 30 PR 2). Only
#: the erase asks for these, so events send without them.
ANALYTICS_ERASE_REQUIRED = ("analytics_api_host", "analytics_project_id", "analytics_api_key")


def _is_set(value: object) -> bool:
    raw = value.get_secret_value() if isinstance(value, SecretStr) else value
    return raw is not None and bool(str(raw).strip())


def unset_names(settings: Settings, names: tuple[str, ...]) -> list[str]:
    """Each of ``names`` that has no value, as the operator reads it."""
    return [f"{env_key(name)} is not set" for name in names if not _is_set(getattr(settings, name))]


def analytics_gaps(settings: Settings, *, erase: bool = False) -> list[str]:
    """Why analytics, switched on, cannot send (or, with ``erase``, also
    erase a person); empty when off or ready.

    **Checked by the web app at startup in every environment**, not only
    production, without ``erase``: on but unconfigured would queue every event
    and send none, with nothing saying so. Not a model validator, for the
    reason `production_gaps` gives.
    """
    if not settings.analytics_enabled:
        return []
    return unset_names(settings, ANALYTICS_REQUIRED + (ANALYTICS_ERASE_REQUIRED if erase else ()))


#: What mirroring members to Emailit needs once it is on (decision 377).
MEMBER_SYNC_REQUIRED = (
    "emailit_api_key",
    "emailit_member_audience_complete_id",
    "emailit_member_audience_incomplete_id",
)


def member_sync_gaps(settings: Settings) -> list[str]:
    """Why the member sync, switched on, cannot run; empty when off or ready.
    Lifecycle tags (`emailit_lifecycle_from`) also need the webhook secret.

    **Checked by the web app at startup in every environment**, as analytics
    is: on but unconfigured would queue every member and send none. One
    audience for both would move each member out of the audience just joined.
    """
    if not settings.emailit_member_sync_enabled:
        return []
    gaps = unset_names(settings, MEMBER_SYNC_REQUIRED)
    # One unsubscribe must stop every series before any series can start.
    if settings.emailit_lifecycle_from is not None:
        gaps += unset_names(settings, ("emailit_webhook_secret",))
    complete = settings.emailit_member_audience_complete_id
    if complete and complete == settings.emailit_member_audience_incomplete_id:
        gaps.append(
            f"{env_key('emailit_member_audience_complete_id')} and "
            f"{env_key('emailit_member_audience_incomplete_id')} are the same audience"
        )
    return gaps


def production_gaps(settings: Settings) -> list[str]:
    """Every reason ``settings`` is unfit for production, empty when it is fit.

    **Checked by the web app at startup, never by ``Settings``**: migrations and
    every script build the same object and need only a DSN, so a model
    validator would stop ``alembic upgrade`` in production too.
    """
    gaps = unset_names(settings, PRODUCTION_REQUIRED)
    if not (settings.supabase_jwks_url or settings.supabase_jwt_secret):
        gaps.append("neither SUPABASE_JWKS_URL nor SUPABASE_JWT_SECRET is set")
    if not settings.cors_origins:
        gaps.append("CORS_ORIGINS is empty")
    if settings.debug:
        gaps.append(f"{env_key('debug')} is on")
    # Every template value's prefix is read here, so a typo such as
    # ``emialit:`` stops the deploy rather than failing each send.
    routed: list[str | None] = []
    for name, templates in (
        ("email_templates", settings.email_templates),
        ("whatsapp_templates", settings.whatsapp_templates),
    ):
        for key, value in templates.items():
            try:
                routed.append(split_template(value)[0])
            except ValueError as exc:
                gaps.append(f"{env_key(name)} {key}: {exc}")
    # Required once any email is routed to Emailit: without the key each of
    # those sends fails, where Loops' key alone looks configured.
    if EMAILIT in routed and not _is_set(settings.emailit_api_key):
        gaps.append(f"{env_key('emailit_api_key')} is not set but an email template is emailit:")
    # Required only while the writing assistant is on: off, nothing calls it.
    if settings.writing_assist_enabled:
        gaps += unset_names(settings, WRITING_ASSIST_REQUIRED)
    if settings.thank_you_reveal_enabled:
        gaps += unset_names(settings, THANK_YOU_REVEAL_REQUIRED)
    gaps += member_sync_gaps(settings)
    return gaps


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, constructed once."""
    return Settings()


def explicit_environment(settings: Settings) -> Environment | None:
    """The environment, only when it was **set**; `None` when it defaulted.

    A tool that writes somewhere must not trust the `local` default: a shell
    that never set `EDUFURTHER_ENVIRONMENT` would pass a plain "is it
    production?" check while pointed at production. `model_fields_set` holds
    what was actually provided.
    """
    return settings.environment if "environment" in settings.model_fields_set else None
