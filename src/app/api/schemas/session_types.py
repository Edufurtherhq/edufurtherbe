"""What a mentor offers — as a stranger sees it, and as its owner does.

**Two models, and the smaller one is the public contract.** `SessionTypeRead`
answers `GET /users/{user_id}/session-types` and is an allowlist that must not
grow; `OwnSessionTypeRead` answers `GET /me/session-types` and adds exactly three
fields. They are declared separately rather than by inheritance — see the second
class for why.


**A session type is the bookable thing** — this mentor's own product, with a
duration and a venue. It is *not* a `service_offering`, which is the closed
six-row taxonomy at `/api/v1/catalog/service-offerings` describing what **kind**
of help exists and is what matching joins on. Two different concepts, and the
word "service" belongs to the other one.

The fields here are an allowlist rather than a projection of the table.
`created_by` is internal attribution and null on every migrated row and stays
out.

**The service offerings (as the list `service_offerings`) and the application
stages (`application_stages`) are now published, and that reverses the reason
they were withheld.** The single
`service_offering`, which only repeated the list's first item, was removed in
#274. They were free text with no
constraint, no vocabulary and no value in any row, so publishing them would have
committed this contract to a shape nobody had designed. Both have a designed
shape now — a reference to the closed six-row taxonomy, and a five-value closed
set — so the argument lapsed rather than being overruled. Adding a field is
additive; it is removing one that is breaking, which is why the bar for adding
was ever high.
"""

from __future__ import annotations

import datetime as dt
from typing import Annotated, Any, Self, cast
from uuid import UUID

from pydantic import BaseModel, BeforeValidator, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.api.schemas.common import (
    Normalised,
    next_available,
    publish_window_minimum,
    refuse_repeats,
)
from app.api.schemas.intake import QuestionRead, QuestionWrite
from app.api.schemas.profile import LookupRef
from app.core.config import BOOKING_WINDOW_CEILING, MIN_BOOKING_WINDOW_DAYS
from app.domain.availability import (
    BREAK_AFTER_MINUTES,
    DEFAULT_DURATION_MINUTES,
    MIN_NOTICE_MINUTES,
    SESSION_DURATION_MINUTES,
    NextAvailableState,
)
from app.domain.enums import ApplicationStage, ConferencingProvider, SessionTypeIcon
from app.domain.intake import MAX_QUESTIONS
from app.domain.meetings import OFFERING_VENUES, PLATFORM_DEFAULT_PROVIDER
from app.domain.sessions import (
    MAX_SESSION_TYPE_OFFERINGS,
    named_stages,
    stage_set_problem,
)


def _int_or_none(value: object) -> int | None:
    return None if value is None else int(str(value))


def _offerings(row: dict[str, object]) -> list[LookupRef]:
    """The service offerings a type covers, in the mentor's order (#205).

    **`LookupRef`s rather than bare slugs**, matching `MentorProfileRead.
    offerings`: a slug alone would make every client join against
    `/catalog/service-offerings` to render a chip, for a six-row table the
    response can carry inline at no cost.
    """
    return [LookupRef(**o) for o in row.get("service_offerings") or []]  # type: ignore[attr-defined]


def _refuse_bad_sets(model: BaseModel) -> None:
    """What the two sets, stages and offerings, refuse before the store sees
    them. Their legacy single fields are gone (#274, decision 293)."""
    fields = model.model_fields_set
    # `[]` is any stage and absent is unchanged; `null` would be a third
    # spelling of one of them, so it is refused rather than guessed at (#215).
    if "application_stages" in fields and getattr(model, "application_stages", None) is None:
        raise ValueError("application_stages: send [] for any stage, or leave it out")
    refuse_repeats(
        getattr(model, "service_offering_ids", None),
        "service_offering_ids: an offering appears twice",
    )


def _stages(row: dict[str, object]) -> list[ApplicationStage]:
    """The stages a type is aimed at, in the mentor's order (#215); empty is any."""
    return [ApplicationStage(str(v)) for v in row.get("application_stages") or []]  # type: ignore[attr-defined]


#: What a set of stages may hold: each stage once, so at most all of them.
MAX_STAGES = len(ApplicationStage)


def _offering_venue(value: object) -> object:
    """Refuse a provider one offering cannot hold (decision 289): `custom` needs
    a URL, which only the mentor's default takes. Before the enum check, so
    `zoom` gets this message too rather than a list that offers `custom`."""
    # `isinstance` first: an unhashable body value must be a 422, not a TypeError.
    if value is not None and not (isinstance(value, str) and value in OFFERING_VENUES):
        raise ValueError(
            "an offering can be held on daily or google_meet; a personal link "
            "(custom) is set as your default at /me/conferencing"
        )
    return value


def _publish_offering_venues(schema: dict[str, Any]) -> None:
    """Publish only the selectable providers, from the constant the validator
    refuses against, so a generated client never offers `custom` (#124)."""
    for item in schema.get("anyOf", []):
        if "enum" in item or "$ref" in item:
            item.clear()
            item.update(type="string", enum=sorted(v.value for v in OFFERING_VENUES))


#: Both writes take it the same way; absent on `PATCH` leaves the offering's.
VENUE_WRITE_DESCRIPTION = (
    "Where sessions of this offering are held: `daily` (EduFurther video) or "
    "`google_meet`, whatever your default is. `null` follows your default "
    "(`/api/v1/me/conferencing`), then the platform's. `custom` is a `422` at "
    "`/meeting_venue`: a personal link is set as your default, not per offering."
)

#: One description for both writes. The static bound is the ceiling the column
#: holds; the configured maximum is checked where settings are known
#: (`deps.core.refuse_window_out_of_range`), because a `Field(le=...)` is fixed at import.
WINDOW_WRITE_DESCRIPTION = (
    f"How many days ahead this offering can be booked: {MIN_BOOKING_WINDOW_DAYS} to the "
    "platform maximum "
    "(`max_booking_window_days` on your mentor profile); outside that range is a 422 "
    "at `/booking_window_days`, except that resending the value already stored for "
    "this offering is accepted. `null` follows your default on your mentor profile."
)


class SessionTypeRead(BaseModel):
    """One offering, and everything needed to ask for its slots."""

    id: str = Field(
        description=(
            "Pass as `session_type_id` to "
            "`/api/v1/users/{user_id}/availability/slots`. A slot's length and "
            "notice come from this offering, so slots cannot be asked for "
            "without naming one."
        )
    )
    name: str
    description: str | None = None
    duration_minutes: int = Field(
        description="How long a session of this type runs, and the step between slots."
    )
    min_notice_minutes: int = Field(
        description=(
            "How far ahead a booking must be made. Slots starting sooner than "
            "this are not offered, which is why the next few hours can look "
            "empty on a mentor who is free."
        )
    )
    service_offerings: list[LookupRef] = Field(
        default_factory=list,
        description=(
            "Every service offering this type covers, at most three, in the mentor's order."
        ),
    )
    application_stages: list[ApplicationStage] = Field(
        default_factory=list,
        description=(
            "Every stage of an application this offering is aimed at, in the "
            "mentor's order. **Empty means any stage.** One of the design's six; "
            "there is no custom stage."
        ),
    )
    icon: SessionTypeIcon | None = Field(
        default=None,
        description=(
            "The icon to show, one of the design's Material Symbols names; "
            "`null` means pick one automatically (from the first topic)."
        ),
    )
    meeting_venue: ConferencingProvider = Field(
        description=(
            "Where the session happens, **resolved** from the mentor's "
            "conferencing options: this offering's own, else the mentor's "
            f"default, else `{PLATFORM_DEFAULT_PROVIDER.value}`. Required, and never null — the "
            "platform fallback is the last step precisely so this field cannot "
            "be absent. The meeting **link** is generated per session and never "
            "appears here: a static room means back-to-back sessions share it "
            "and an early joiner walks into the previous one."
        ),
    )
    is_featured: bool = Field(
        default=False,
        description=("The one offering this mentor puts first (at most one); it is listed first."),
    )
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    is_starter: bool = Field(
        default=False,
        description=(
            'The offering onboarding created for the mentor ("Created for you"). '
            "Set when it was created and never changed; at most one per mentor."
        ),
    )
    requires_booking_confirmation: bool = Field(
        # Always sent. The default only keeps it out of the spec's `required`, so
        # the frontend's CI, which pulls the published spec, does not break the
        # day this field appears (FE, 2026-10-09; the `in_room_at` precedent).
        default=False,
        description=(
            "Whether booking this offering is a **request** the mentor must accept "
            "(`true`), or confirms at once (`false`). **Resolved**: the offering's own "
            "setting, else its mentor's, exactly as `POST /api/v1/sessions` applies it. "
            "Show it before the mentee sends the request."
        ),
    )
    booking_window_days: int = Field(
        description=(
            "How many days ahead this offering can be booked, **resolved**: its own "
            "window, else its mentor's, else the platform default — and never more "
            "than the platform maximum. Show dates up to this in the booking modal."
        ),
    )
    questions: list[QuestionRead] = Field(
        default_factory=list,
        description=(
            "The intake form a mentee fills in when booking this offering: its live "
            "questions in order, choice options included. Empty means no form. "
            "Answer them as `answers` on `POST /api/v1/sessions` (#207)."
        ),
    )
    # Always sent; the defaults only keep both out of `required` (decision 284).
    next_available_at: dt.datetime | None = Field(
        default=None,
        description=(
            "The first instant **this offering** could be booked, within its booking "
            "window: the mentor-level `next_available_at`, for this offering alone, "
            "which is the earliest of its offerings'. **Non-null only when "
            "`next_available_state` is `open`.** Stored and refreshed by a job "
            "(ADR 0029), so it can lag the mentor's calendar by a few minutes; "
            "booking always reads live slots."
        ),
    )
    next_available_state: NextAvailableState = Field(
        default=NextAvailableState.REFRESHING,
        description=(
            "What a null `next_available_at` means, as the mentor-level field of the "
            "same name, for this offering alone. `open`: the time is shown. `none`: "
            "nothing free for this offering within its booking window, or the mentor "
            "is not taking bookings. `refreshing`: not recomputed since a booking, an "
            "hours or offering change, or since this offering was added, or its "
            "time's booking deadline has passed: unknown, not empty."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, object]) -> SessionTypeRead:
        return cls(
            id=str(row["id"]),
            name=str(row["name"]),
            description=str(row["description"]) if row["description"] else None,
            duration_minutes=int(str(row["duration_minutes"])),
            min_notice_minutes=int(str(row["min_notice_minutes"])),
            meeting_venue=ConferencingProvider(str(row["meeting_venue"])),
            service_offerings=_offerings(row),
            application_stages=_stages(row),
            icon=SessionTypeIcon(str(row["icon"])) if row.get("icon") else None,
            is_featured=bool(row.get("is_featured")),
            is_starter=bool(row.get("is_starter")),
            requires_booking_confirmation=bool(row["requires_booking_confirmation"]),
            booking_window_days=int(str(row["booking_window_days"])),
            questions=[
                QuestionRead.from_row(q)
                for q in cast("list[dict[str, object]]", row.get("questions") or [])
            ],
            **next_available(row),
        )


class PendingDeletionRead(BaseModel):
    """When a scheduled offering goes, and what holds it (#218). Derived from its
    sessions each read, so a cancellation moves both."""

    deletes_after: dt.datetime | None = Field(
        description=(
            "When the last booked session on it ends (UTC). `null` once none is "
            "left: it is deleted at the next hourly run."
        )
    )
    booked_count: int = Field(
        description="Sessions still booked on it: awaiting your decision, or agreed."
    )


class OwnSessionTypeRead(BaseModel):
    """One offering, as the mentor who owns it sees it.

    **A separate model rather than a subclass of `SessionTypeRead`, deliberately.**
    Inheritance would express "the public shape plus three", which is true today
    and is exactly the coupling worth refusing: the public model is an allowlist
    whose whole job is not to grow, and a field added to it would arrive here
    silently — or, worse, tempt somebody to add `is_active` to the parent because
    that is where the other five live. Two declarations is the cost of keeping the
    two contracts independently reviewable, and a test asserts each key set.

    The three fields below are the entire difference.
    """

    id: str = Field(
        description=(
            "Stable across a rename, and the id `sessions.session_type_id` "
            "records. Also what the public `/users/{user_id}/session-types` "
            "returns for the same offering — the two endpoints describe the same "
            "rows, not two populations."
        )
    )
    name: str
    description: str | None = None
    duration_minutes: int = Field(
        description=(
            "How long a session of this type runs, and the step between slots — "
            "**resolved**: this offering's own, else your default, else "
            f"{DEFAULT_DURATION_MINUTES}. `duration_inherited` says which."
        )
    )
    min_notice_minutes: int = Field(
        description=(
            "How far ahead a booking must be made against this offering, "
            "**resolved** like `duration_minutes`; `min_notice_inherited` says which."
        )
    )
    duration_inherited: bool = Field(
        description=(
            "`true` when this offering sets no length of its own and "
            "`duration_minutes` is your default (or the platform's)."
        )
    )
    min_notice_inherited: bool = Field(
        description=(
            "`true` when this offering sets no notice of its own and "
            "`min_notice_minutes` is your default (or the platform's)."
        )
    )
    meeting_venue: ConferencingProvider = Field(
        description=(
            "Where this offering is held, **resolved** the same way the public "
            "endpoint resolves it: this offering's own conferencing option, "
            f"else your default, else `{PLATFORM_DEFAULT_PROVIDER.value}`. Never null. The meeting "
            "**link** is generated per session and never appears here."
        ),
    )
    # Always sent; the default only keeps it out of `required` (decision 289).
    meeting_venue_inherited: bool = Field(
        default=True,
        description=(
            "`true` when this offering chose no venue and `meeting_venue` is your "
            "default (or the platform's); `false` when you set one for it."
        ),
    )
    is_active: bool = Field(
        description=(
            "Whether this offering is currently on offer. **`false` covers off, "
            "closed and hidden alike** — a switched-off offering is invisible in "
            "search *and* unbookable by direct link.\n\n"
            "This is the field the public endpoint has no way to express: it "
            "returns only active offerings, so a paused one is simply absent "
            "there. Here it is present and flagged, which is what a management "
            "list needs in order to offer switching it back on."
        )
    )
    # No description states how many rows hold a value. Three places in this
    # repository said these columns had "no value anywhere in the data", and the
    # migration that gave one a foreign key made all three false — a published
    # contract is the worst place to keep a fact with an expiry date on it.
    service_offerings: list[LookupRef] = Field(
        default_factory=list,
        description=("Every service offering this type covers, at most three, in your order."),
    )
    application_stages: list[ApplicationStage] = Field(
        default_factory=list,
        description=(
            "Every stage of an application this offering is aimed at, in your "
            "order; empty means any stage."
        ),
    )
    icon: SessionTypeIcon | None = Field(
        default=None,
        description=(
            "The icon to show, one of the design's Material Symbols names; "
            "`null` means pick one automatically (from the first topic)."
        ),
    )

    requires_booking_confirmation: bool | None = Field(
        default=None,
        description=(
            "This offering's own approval setting; `null` means it follows your mentor profile's."
        ),
    )
    booking_window_days: int | None = Field(
        default=None, description="This offering's own window in days; `null` inherits."
    )
    effective_booking_window_days: int = Field(
        description=(
            "The window this offering actually uses: its own, else yours, else the "
            "platform default, capped at the platform maximum."
        ),
    )
    break_after_minutes: int | None = Field(
        default=None, description="This offering's own break in minutes; `null` inherits."
    )
    is_featured: bool = Field(
        default=False,
        description=(
            "Whether this is the offering you put first. At most one; featuring "
            "another un-features this, and hiding it un-features it."
        ),
    )
    # Always sent; the default only keeps it out of `required` for the frontend's CI.
    is_starter: bool = Field(
        default=False,
        description=(
            'The offering onboarding created for the mentor ("Created for you"). '
            "Set when it was created and never changed; at most one per mentor."
        ),
    )
    uses_own_windows: bool = Field(
        default=False,
        description=(
            "True when this offering books into its own scheduling windows and "
            "nowhere else; false when it follows your Calendar weekly hours."
        ),
    )
    question_count: int = Field(
        default=0,
        ge=0,
        description=(
            "How many questions this offering's booking form asks: the length of "
            "`GET /me/session-types/{id}/questions` for it."
        ),
    )
    #: The live sessions holding it, on every row — so the delete confirm can say
    #: whether deleting waits for them before the mentor chooses (#218). The same
    #: two figures `pending_deletion` carries once it does.
    booked_count: int = Field(
        description="Sessions booked on it now: awaiting your decision, or agreed."
    )
    last_booked_ends_at: dt.datetime | None = Field(
        description=(
            "When the last of those ends (UTC), or `null` if none. Deleting it now "
            "would be scheduled for this time; with none, it is deleted at once."
        )
    )
    pending_deletion: PendingDeletionRead | None = Field(
        default=None,
        description=(
            "Set when you deleted this offering while sessions were booked on it: it "
            "is hidden, and goes once the last of them is over. `null` otherwise. "
            "`POST .../restore` cancels it."
        ),
    )

    @classmethod
    def from_row(cls, row: dict[str, object]) -> OwnSessionTypeRead:
        # Read once, used twice: the row's figures and the schedule's are the
        # same values, so they cannot disagree.
        booked_count = int(str(row.get("booked_count") or 0))
        last_booked_ends_at = cast("dt.datetime | None", row.get("deletes_after"))
        return cls(
            id=str(row["id"]),
            name=str(row["name"]),
            description=str(row["description"]) if row["description"] else None,
            duration_minutes=int(str(row["duration_minutes"])),
            min_notice_minutes=int(str(row["min_notice_minutes"])),
            duration_inherited=bool(row["duration_inherited"]),
            min_notice_inherited=bool(row["min_notice_inherited"]),
            meeting_venue=ConferencingProvider(str(row["meeting_venue"])),
            meeting_venue_inherited=bool(row["meeting_venue_inherited"]),
            is_active=bool(row["is_active"]),
            requires_booking_confirmation=(
                None
                if row["requires_booking_confirmation"] is None
                else bool(row["requires_booking_confirmation"])
            ),
            booking_window_days=_int_or_none(row.get("booking_window_days")),
            effective_booking_window_days=int(str(row["effective_booking_window_days"])),
            break_after_minutes=_int_or_none(row.get("break_after_minutes")),
            service_offerings=_offerings(row),
            application_stages=_stages(row),
            icon=SessionTypeIcon(str(row["icon"])) if row.get("icon") else None,
            is_featured=bool(row.get("is_featured")),
            is_starter=bool(row.get("is_starter")),
            uses_own_windows=bool(row.get("uses_own_windows")),
            question_count=int(str(row.get("question_count") or 0)),
            booked_count=booked_count,
            last_booked_ends_at=last_booked_ends_at,
            pending_deletion=(
                PendingDeletionRead(deletes_after=last_booked_ends_at, booked_count=booked_count)
                if row.get("deletion_scheduled_at") is not None
                else None
            ),
        )


def _refuse_repeated_stages[Write: MentorSessionTypeWrite | MentorSessionTypePatch](
    model: Write,
) -> Write:
    """`stage_set_problem`, asked at the boundary so a repeated stage is a 422
    early. **One function, called from both write models**, and the rule itself
    is the domain's; the store asks it again before writing a set (#215).
    """
    sent = named_stages(model.model_dump(exclude_unset=True)) or []
    problem = stage_set_problem(sent)
    if problem is not None:
        raise ValueError(problem[1])
    return model


class _SessionTypeWriteBase(Normalised):
    """What every session-type write refuses, declared once for create and patch.

    **A removed field is refused, not ignored** (#274). An unknown key is
    otherwise dropped silently, so a client still sending one would get a `2xx`
    for a change that never happened: a type left unclassified that it believes
    it classified. Declared as a hidden field rather than checked on the raw
    body so the `422` points at it (`/service_offering_id`); never dumped, never
    published, and never valid.
    The stage pair went the same way (decision 293): `application_stage` for
    `application_stages`, and `custom_stage_label`, which had no stage left to
    label. Refused even as `null`, because the field itself is gone.
    """

    service_offering_id: SkipJsonSchema[object] = Field(default=None, exclude=True)
    application_stage: SkipJsonSchema[object] = Field(default=None, exclude=True)
    custom_stage_label: SkipJsonSchema[object] = Field(default=None, exclude=True)

    @field_validator("service_offering_id", mode="before")
    @classmethod
    def _removed(cls, _value: object) -> object:
        raise ValueError("service_offering_id was removed; send service_offering_ids instead")

    @field_validator("application_stage", mode="before")
    @classmethod
    def _stage_removed(cls, _value: object) -> object:
        raise ValueError("application_stage was removed; send application_stages instead")

    @field_validator("custom_stage_label", mode="before")
    @classmethod
    def _label_removed(cls, _value: object) -> object:
        raise ValueError("custom_stage_label was removed; there is no custom stage")


class MentorSessionTypeWrite(_SessionTypeWriteBase):
    """A new offering, as its mentor describes it.

    **`meeting_venue` is a provider name, not an option id** (decision 289).
    The store turns it into the mentor's own row for that provider, creating it
    as a non-default row if missing. `custom` is refused: it would need a URL
    this endpoint does not ask for. Null, or absent, leaves
    `conferencing_option_id` null, which resolves to the mentor's default and
    then to the platform fallback.

    **`is_active` is absent too, and that is not the same reason.** A new
    offering is active; there is no draft state, and `POST {"is_active": false}`
    would be a client asking to create something invisible. It is writable on
    `PATCH`, where switching one off is the whole point.
    """

    name: str = Field(max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    #: The `CHECK` on the column, restated at the boundary so a bad value is a
    #: 422 naming the field rather than a 500 naming a constraint. Pinned against
    #: the constraint by a test, per non-negotiable #8 — the copy is real and
    #: this is the mechanism that keeps it honest.
    #:
    #: **Null, or absent, follows the mentor's default** (#216), then the
    #: platform's.
    duration_minutes: int | None = Field(
        default=None,
        ge=SESSION_DURATION_MINUTES[0],
        le=SESSION_DURATION_MINUTES[1],
        description=(
            f"Minutes ({SESSION_DURATION_MINUTES[0]}-{SESSION_DURATION_MINUTES[1]}); "
            "`null` follows your default on your mentor profile, then "
            f"{DEFAULT_DURATION_MINUTES}."
        ),
    )
    #: **The product rule, and the boundary is where it lives** (settled decision
    #: #104). 24 hours is the platform floor and 72 the current ceiling; the
    #: column's `CHECK` is sanity only — `BETWEEN 0 AND 43200` — because a
    #: database refuses what is *impossible* and an application refuses what is
    #: *disallowed*. When `booking_policies` lands this range moves there and
    #: becomes a config change rather than a migration.
    #:
    #: **Null, or absent, follows the mentor's default, then the floor** (#216).
    min_notice_minutes: int | None = Field(
        default=None,
        ge=MIN_NOTICE_MINUTES[0],
        le=MIN_NOTICE_MINUTES[1],
        description=(
            f"Minutes of notice ({MIN_NOTICE_MINUTES[0]}-{MIN_NOTICE_MINUTES[1]}, 24 "
            "to 72 hours); `null` follows your default, then 24 hours."
        ),
    )
    #: The set, in order, at most `MAX_SESSION_TYPE_OFFERINGS` (#205). An empty
    #: list leaves the type unclassified, which is not an error: it simply
    #: matches no filter. `[]` clears it; absent leaves it.
    service_offering_ids: list[UUID] | None = Field(
        default=None,
        max_length=MAX_SESSION_TYPE_OFFERINGS,
        description=(
            f"The service offerings this type covers, at most "
            f"{MAX_SESSION_TYPE_OFFERINGS}, in the order to show them; each once. "
            "`[]` clears them."
        ),
    )
    #: The stage set, in order, each once (#215). `[]` means any stage; absent
    #: leaves it.
    application_stages: list[ApplicationStage] | None = Field(
        default=None,
        max_length=MAX_STAGES,
        description=(
            "Every stage this offering is aimed at, in the order to show them; each "
            "once, from the design's six. `[]` means any stage. The retired stages "
            "and `other` are refused."
        ),
    )
    #: `null` inherits the mentor's own setting; `true` asks the mentor to accept
    #: each request, `false` confirms bookings at once (#199). Booking already
    #: resolves it with `COALESCE`, so this only makes it writable.
    requires_booking_confirmation: bool | None = Field(
        default=None,
        description=(
            "Whether bookings of this offering wait for your approval. `null` "
            "follows your own setting on your mentor profile; `true` or `false` "
            "overrides it for this offering."
        ),
    )
    #: How far ahead, and the break after each session (#204). `null` inherits
    #: the mentor's default, then the platform's (the full horizon, no break).
    booking_window_days: int | None = Field(
        default=None,
        ge=1,
        le=BOOKING_WINDOW_CEILING,
        json_schema_extra=publish_window_minimum,
        description=WINDOW_WRITE_DESCRIPTION,
    )
    break_after_minutes: int | None = Field(
        default=None,
        ge=BREAK_AFTER_MINUTES[0],
        le=BREAK_AFTER_MINUTES[1],
        description=(
            "Minutes of break after each session of this offering "
            f"({BREAK_AFTER_MINUTES[0]}-{BREAK_AFTER_MINUTES[1]}); no session of yours "
            "can start inside it. `null` follows your default."
        ),
    )
    #: One of the design's icons, or `null` for the automatic pick (#198).
    icon: SessionTypeIcon | None = None
    meeting_venue: Annotated[ConferencingProvider | None, BeforeValidator(_offering_venue)] = Field(
        default=None,
        description=VENUE_WRITE_DESCRIPTION,
        json_schema_extra=_publish_offering_venues,
    )
    #: **The starter** ("Created for you"): onboarding's offering. Only here, and
    #: refused on `PATCH`, so it never changes after the create.
    is_starter: bool = Field(
        default=False,
        description=(
            '`true` marks the offering onboarding creates for you ("Created for '
            'you"). At most one per mentor: a second is a `409` while the first '
            "exists. Set only here; it never changes afterwards."
        ),
    )
    #: The intake questions, created **in the same transaction** as the offering
    #: (#196): a question refused refuses the whole create, so a mentor never
    #: ends up with a live offering and half its form. Each is a `QuestionWrite`,
    #: exactly as `POST .../questions` takes one, at most `MAX_QUESTIONS`.
    questions: list[QuestionWrite] = Field(
        default_factory=list,
        max_length=MAX_QUESTIONS,
        description=(
            f"The offering's intake questions, at most {MAX_QUESTIONS}, created with it "
            "in one transaction — any invalid question refuses the whole request."
        ),
    )

    @model_validator(mode="after")
    def _label_matches_stage(self) -> Self:
        _refuse_bad_sets(self)
        return _refuse_repeated_stages(self)


class MentorSessionTypePatch(_SessionTypeWriteBase):
    """A change to one offering. Every field optional; absent is not null.

    **`is_active` appears here and not on the create model.** Deactivating is a
    bare boolean with no cascade — it hides the offering from new bookings and
    leaves existing ones alone — so industry practice keeps it a field rather
    than an action endpoint, which is reserved for transitions with side effects.
    Draft-to-publish, when it lands, *is* such a transition and gets its own
    endpoint; it must not be modelled as `PATCH {"status": ...}`.

    **Nothing refuses a deactivation any more.** While
    `trg_refuse_retiring_a_primary_offering` existed this toggle needed the same
    `409` mapping as `DELETE` or it returned a 500. The trigger went with the
    pointer, so the toggle is now plain — see `test_offering_retirement.py`.
    """

    name: str | None = Field(default=None, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    #: `null` switches the offering to inheriting (#216); absent leaves it.
    duration_minutes: int | None = Field(
        default=None,
        ge=SESSION_DURATION_MINUTES[0],
        le=SESSION_DURATION_MINUTES[1],
        description="Minutes; `null` follows your default, absent leaves it as it is.",
    )
    min_notice_minutes: int | None = Field(
        default=None,
        ge=MIN_NOTICE_MINUTES[0],
        le=MIN_NOTICE_MINUTES[1],
        description=(
            "Minutes of notice, 24 to 72 hours; `null` follows your default, absent "
            "leaves it as it is."
        ),
    )
    #: The set, in order, at most `MAX_SESSION_TYPE_OFFERINGS` (#205). An empty
    #: list leaves the type unclassified, which is not an error: it simply
    #: matches no filter. `[]` clears it; absent leaves it.
    service_offering_ids: list[UUID] | None = Field(
        default=None,
        max_length=MAX_SESSION_TYPE_OFFERINGS,
        description=(
            f"The service offerings this type covers, at most "
            f"{MAX_SESSION_TYPE_OFFERINGS}, in the order to show them; each once. "
            "`[]` clears them."
        ),
    )
    #: The stage set, in order, each once (#215). `[]` means any stage; absent
    #: leaves it.
    application_stages: list[ApplicationStage] | None = Field(
        default=None,
        max_length=MAX_STAGES,
        description=(
            "Every stage this offering is aimed at, in the order to show them; each "
            "once, from the design's six. `[]` means any stage. The retired stages "
            "and `other` are refused."
        ),
    )
    #: `null` inherits the mentor's own setting; `true` asks the mentor to accept
    #: each request, `false` confirms bookings at once (#199). Booking already
    #: resolves it with `COALESCE`, so this only makes it writable.
    requires_booking_confirmation: bool | None = Field(
        default=None,
        description=(
            "Whether bookings of this offering wait for your approval. `null` "
            "follows your own setting on your mentor profile; `true` or `false` "
            "overrides it for this offering."
        ),
    )
    #: How far ahead, and the break after each session (#204). `null` inherits
    #: the mentor's default, then the platform's (the full horizon, no break).
    booking_window_days: int | None = Field(
        default=None,
        ge=1,
        le=BOOKING_WINDOW_CEILING,
        json_schema_extra=publish_window_minimum,
        description=WINDOW_WRITE_DESCRIPTION,
    )
    break_after_minutes: int | None = Field(
        default=None,
        ge=BREAK_AFTER_MINUTES[0],
        le=BREAK_AFTER_MINUTES[1],
        description=(
            "Minutes of break after each session of this offering "
            f"({BREAK_AFTER_MINUTES[0]}-{BREAK_AFTER_MINUTES[1]}); no session of yours "
            "can start inside it. `null` follows your default."
        ),
    )
    #: One of the design's icons, or `null` for the automatic pick (#198).
    icon: SessionTypeIcon | None = None
    meeting_venue: Annotated[ConferencingProvider | None, BeforeValidator(_offering_venue)] = Field(
        default=None,
        description=VENUE_WRITE_DESCRIPTION,
        json_schema_extra=_publish_offering_venues,
    )
    is_active: bool | None = None
    #: **`bool`, not `bool | None`** — an explicit `null` is a `422`, and the
    #: `None` default is never written (`exclude_unset`); it keeps the spec from
    #: publishing a default a generated client would type as always sent (#217).
    is_featured: bool = Field(  # type: ignore[assignment]
        default=None,
        description=(
            "`true` puts this offering first and un-features your current one; "
            "`false` un-features it. Only an offering on offer can be featured."
        ),
    )

    #: **Refused, not ignored** (as `service_offering_id` above): the starter is
    #: fixed at create, so a `PATCH` sending it is a `422` at `/is_starter`.
    is_starter: SkipJsonSchema[object] = Field(default=None, exclude=True)

    @field_validator("is_starter", mode="before")
    @classmethod
    def _fixed_starter(cls, _value: object) -> object:
        raise ValueError("is_starter is set when the offering is created and cannot change")

    @model_validator(mode="after")
    def _label_matches_stage(self) -> Self:
        _refuse_bad_sets(self)
        return _refuse_repeated_stages(self)


class DeletionScheduledRead(BaseModel):
    """What `DELETE` answers when booked sessions hold an offering: `202` (#218)."""

    scheduled: bool = Field(default=True, description="Always `true` on a `202`.")
    deletes_after: dt.datetime = Field(description="When the last booked session on it ends (UTC).")
    booked_count: int = Field(description="Sessions still booked on it.")


class SessionTypeCreated(BaseModel):
    """What creating a session type answers (#196)."""

    id: UUID
    question_ids: list[UUID] = Field(
        description="The ids of the `questions` sent, in the order they were sent."
    )
