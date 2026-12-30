"""Shapes every list endpoint shares.

**The envelope is the part that must be right on day one.** A bare JSON array has
nowhere to put pagination metadata, so adding it later is a breaking change for
every client already parsing the array — which is why the migration package says
*"cursor pagination on every list endpoint. Retrofitting is a breaking API
change."*

So every list returns `Page`, including the ones that will never need a second
page. `degree_levels` has six rows and `next_cursor` will be `null` forever; the
cost is one key, and the benefit is that the day a list does grow, nothing on the
other side has to change.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    EmailStr,
    Field,
    model_validator,
)

from app.core.config import MIN_BOOKING_WINDOW_DAYS
from app.core.errors import ValidationError
from app.domain.availability import NextAvailableState
from app.domain.emails import normalise_email
from app.domain.enums import CoverArt, CoverColor
from app.domain.social_links import MAX_LENGTH, SocialNetwork, canonical_social

#: Anything above this is clamped rather than refused. A client asking for 5,000
#: rows has made a mistake, and a 422 in the middle of an autocomplete is a worse
#: answer than the 50 it should have asked for.
MAX_PAGE_SIZE = 50
DEFAULT_PAGE_SIZE = 10

#: The offset-paged admin queues' bound and default, wider than a cursor page:
#: a reviewer clears a queue in one screen.
QUEUE_PAGE_SIZE = 200
QUEUE_DEFAULT_SIZE = 50

#: The longest term an admin's person search accepts (mentees, mentors, the
#: user picker); a name or an email is far shorter.
MAX_QUERY_LENGTH = 200

#: Lookup lists serve select boxes rather than autocomplete, and `countries` is
#: 249 rows a client wants in one call — so their page is larger than a search's.
LOOKUP_PAGE_SIZE = 300

#: How a session's minutes count, in every stats field that sums them
#: (`session_stats.counted_minutes`): one sentence, so the fields cannot
#: describe the rule differently.
COUNTED_MINUTES = (
    "Each session counts the longer of its booked length and, for EduFurther "
    "video, the minutes the mentor and the mentee were both in the room; Google "
    "Meet and older sessions count their booked length."
)


def next_available(row: dict[str, Any]) -> dict[str, Any]:
    """`next_available_at` and `next_available_state` from a row carrying both.

    **The stored time is only a claim while the state says `open`.** The state
    is computed once in SQL; this is the one place it gates the time, for the
    card, the profile and each of its session types alike.
    """
    state = row["next_available_state"]
    return {
        "next_available_at": (
            row["next_available_at"] if state == NextAvailableState.OPEN else None
        ),
        "next_available_state": state,
    }


class AvatarFocusRead(BaseModel):
    """Where to centre an avatar: the main face, as 0..1 fractions of the image.

    For CSS, `object-position: {x * 100}% {y * 100}%`. `null` on the parent
    when no face was found or the photo has not been processed yet — fall back
    to the client's default crop (settled decision #180).

    **Sent wherever `avatar_url` is**: the discovery card, the featured mentor,
    the public profile, a session's party cards and `/me`. A photo framed well
    in one place and badly in another is the same problem, moved.
    """

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)

    @classmethod
    def of(cls, x: object, y: object) -> AvatarFocusRead | None:
        """From the two stored columns; `None` unless both are set."""
        if x is None or y is None:
            return None
        return cls(x=float(str(x)), y=float(str(y)))


def _publish_no_default(schema: dict[str, Any]) -> None:
    """Drop a field's `default` from the spec, for a response field that is always sent."""
    schema.pop("default", None)


#: A card's `cover_art`: always sent, but **published with no `default`**: the
#: frontend's generator types a property with one as required (owner,
#: 2026-10-20). Filled by `CoverRead.cover_of`.
CoverArtField = Annotated[
    CoverArt,
    Field(
        default=CoverArt.NONE,
        description="What is drawn over the cover colour. `none` when they chose none.",
        json_schema_extra=_publish_no_default,
    ),
]


class CoverRead(BaseModel):
    """A person's cover, wherever their avatar is sent: the initials sit on its
    tone (owner, 2026-10-20), so a card that drew it differently from the
    profile would show the same person two ways.

    Read off the person's `user_profiles` row, joined on the **live** user, so a
    deleted party, or one with no profile row, reads the automatic cover.
    """

    cover_color: CoverColor | None = Field(
        default=None,
        description=(
            "The colour they chose for their cover, one of `CoverColor`'s keys. "
            "`null` means automatic: hash the person's id over `CoverColor`'s "
            "values, in their published order. A mentee has no cover picker, so "
            "theirs is normally automatic."
        ),
    )
    cover_art: CoverArtField

    @staticmethod
    def cover_of(color: object, art: object) -> dict[str, Any]:
        """The two fields from their stored columns; a missing row is automatic."""
        return {
            "cover_color": CoverColor(str(color)) if color is not None else None,
            "cover_art": CoverArt(str(art)) if art is not None else CoverArt.NONE,
        }


class PersonCardRead(BaseModel):
    """A person's name and photo, as every card of them draws it: a party, a
    chat's person, a search result, a profile and a met mentor. Never published
    on its own. **Every field is nullable**: a migrated user may have none, and a
    deleted account loses them all.
    """

    first_name: str | None = None
    last_name: str | None = None
    avatar_url: str | None = None
    #: Where to centre `avatar_url`; `null` means the client's default crop.
    avatar_focus: AvatarFocusRead | None = None


class PersonBaseRead(CoverRead, PersonCardRead):
    """The fields every view of another person shares: a session's party
    (`PartyRead`) and somebody you can message (`PersonRead`). Never published
    on its own; each extends it with what it is about.

    **Every name here is nullable, and that is the data rather than caution**:
    a migrated user may have none. A person who deleted their account keeps
    their place and loses their name, avatar, focus, cover and school.
    """

    id: str
    #: The person deleted their account (#93, amended 2026-09-29). Their place
    #: stays; their name, avatar and focus are null. Render it as a deleted
    #: account rather than as a missing name, which migrated rows have too.
    deleted: bool = False
    degree: str | None = Field(
        default=None,
        description=(
            "The degree that best describes this party, as the discovery card "
            "and a review's byline describe a person: their highest, then most "
            'recent ("BSc"). With `institution`, the pending card\'s '
            '"BSc Student at FUTA"; the wording is the client\'s. `null` with no '
            "education entry, or when they deleted their account."
        ),
    )
    institution: str | None = Field(
        default=None,
        description=(
            "Where that degree is from: the registry's name, else what the person "
            "typed. `null` as for `degree`."
        ),
    )

    @staticmethod
    def fields_of(row: Mapping[str, object], prefix: str = "") -> dict[str, Any]:
        """The shared fields from a flat row, its columns named ``{prefix}id``,
        ``{prefix}first_name`` and so on. One builder, so a session's party and a
        chat's person cannot drift apart."""

        def text(name: str) -> str | None:
            value = row.get(f"{prefix}{name}")
            return str(value) if value is not None else None

        return {
            "id": str(row[f"{prefix}id"]),
            "deleted": bool(row.get(f"{prefix}deleted")),
            "first_name": text("first_name"),
            "last_name": text("last_name"),
            "avatar_url": text("avatar_url"),
            "avatar_focus": AvatarFocusRead.of(
                row.get(f"{prefix}avatar_focus_x"), row.get(f"{prefix}avatar_focus_y")
            ),
            **CoverRead.cover_of(row.get(f"{prefix}cover_color"), row.get(f"{prefix}cover_art")),
            "degree": text("degree"),
            "institution": text("institution"),
        }


class AvatarFocusWrite(AvatarFocusRead):
    """A mentor's own choice of where to centre their photo — the read's shape.

    The same bounds as the read, because it *is* the read: a point the client
    shows is a point it may send back. Stored to the column's precision
    (`domain.avatar_focus.PLACES`), which is what the read returns.
    """

    model_config = ConfigDict(extra="forbid")


class SessionTypeRefRead(BaseModel):
    """Which of a mentor's offerings something was about: `{id, name}`.

    One shape for every reader that names an offering beside something else —
    a review's topic (#185) and a session's heading. The name is the offering's
    **current** name, read whatever its state: retiring an offering does not
    change what an old session was about.
    """

    id: UUID
    name: str = Field(description="The offering's name as it is now.")

    @classmethod
    def of(cls, type_id: object, name: object) -> Self | None:
        """From the joined pair; `None` when the row names no offering."""
        if type_id is None:
            return None
        return cls(id=UUID(str(type_id)), name=str(name))


class ServiceOfferingRead(BaseModel):
    """One kind of help: an offering from the platform's closed taxonomy.

    The six-row taxonomy from settled decision #53 — **not** a session type.
    This is *what kind of help*; a session type is the bookable product with a
    duration and a notice window. Both words are in the domain vocabulary
    because they are close enough to be swapped by accident. Here rather than
    beside the mentor card because a review names its offerings too (decision 283).
    """

    slug: str = Field(description="Pass as `?offering=` to filter by this offering.")
    display_name: str


class Page[T](BaseModel):
    """One page of results, and how to ask for the next.

    ``next_cursor`` is **opaque**. Clients must not construct, parse or reason
    about it — that is what lets the cursor's encoding change without breaking
    them, and it is the whole reason for preferring cursors to offsets. ``null``
    means there is no next page.
    """

    data: list[T]
    next_cursor: str | None = Field(
        default=None,
        description=(
            "Pass back as `cursor` to fetch the next page. Opaque — do not parse "
            "or construct it. `null` means this is the last page."
        ),
    )


def refuse_repeats(values: list[Any] | None, message: str) -> None:
    """A list of ids that names one twice is refused at the list, before the
    unique index behind it can answer with a 500. `message` names what repeated."""
    if values is not None and len(set(values)) != len(values):
        raise ValueError(message)


def encode_cursor(sort_key: str, row_id: UUID) -> str:
    """The keyset position, as one opaque token.

    Base64 of the two ordering columns. Opaque is not security — anyone can
    decode it — it is a contract: a client that cannot read the cursor cannot
    build one, so the encoding stays ours to change.

    **``sort_key`` rather than ``display_name``.** ADR 0016's amendment makes
    this general: the id alone is the cursor when display order *is* id order,
    and otherwise the cursor is the sort column plus the id. The catalogues sort
    by name and sessions sort by ``starts_at``, so the parameter is whatever
    column the list is ordered on — rendered as a string, because the token is
    text either way. Naming it for the first caller would have made the second
    one pass a timestamp to something called a display name.
    """
    raw = f"{sort_key}\x00{row_id}".encode()
    return base64.urlsafe_b64encode(raw).decode()


def decode_cursor(cursor: str | None) -> tuple[str, UUID] | None:
    """A cursor back into a keyset position, or a refusal.

    A malformed cursor is a **client** error, not a server one, and not something
    to silently treat as "start from the beginning" — that would answer a paging
    bug with page one forever, which looks like working software and loses rows.
    """
    if cursor is None:
        return None
    try:
        sort_key, _, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().partition("\x00")
        return sort_key, UUID(row_id)
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValidationError("cursor is not a cursor this endpoint issued") from exc


def encode_id_cursor(row_id: UUID) -> str:
    """A position by the last row's id alone, for a list that reads its sort key
    back from that row: the key never travels. For a key that is personal data
    (a name, an address), which a URL carries into access logs."""
    return encode_cursor("", row_id)


def decode_id_cursor(cursor: str | None) -> UUID | None:
    """An id cursor back into the id, or a `422` for any other kind of token."""
    decoded = decode_cursor(cursor)
    if decoded is None:
        return None
    sort_key, row_id = decoded
    if sort_key:
        raise ValidationError("cursor is not a cursor this endpoint issued")
    return row_id


def encode_browse_cursor(taking_bookings: bool, row_id: UUID) -> str:
    """The Explore browse position: the group, then the id (#220).

    Browse orders bookable mentors first, so the group is the leading sort
    column and ADR 0016's two-part form applies — a cursor on the id alone
    would compare across the boundary and skip or repeat mentors.
    """
    return encode_cursor("1" if taking_bookings else "0", row_id)


def decode_browse_cursor(cursor: str | None) -> tuple[bool, UUID] | None:
    """A browse cursor back into `(taking_bookings, id)`, or a `422`.

    A cursor minted before the group was in it (the id alone) is refused, not
    guessed at: the frontend restarts from page 1 on a `422`, which is agreed.
    """
    decoded = decode_cursor(cursor)
    if decoded is None:
        return None
    group, row_id = decoded
    if group not in {"0", "1"}:
        raise ValidationError("cursor is not a cursor this endpoint issued")
    return group == "1", row_id


#: Marks a soonest-first session cursor. **Only `asc` is tagged**: newest first
#: is the default and predates `order`, so its cursors stay exactly as clients
#: already hold them. A timestamp never starts with this letter.
ASCENDING_CURSOR_TAG = "a"


def encode_session_cursor(starts_at: str, row_id: UUID, *, ascending: bool) -> str:
    """A session-list position that remembers which way it was going."""
    return encode_cursor(f"{ASCENDING_CURSOR_TAG if ascending else ''}{starts_at}", row_id)


def decode_session_cursor(cursor: str | None, *, ascending: bool) -> tuple[str, UUID] | None:
    """A session cursor back into `(starts_at, id)`, or a `422` when it was minted
    for the other direction — a page from the wrong place looks like working
    software and loses rows."""
    decoded = decode_cursor(cursor)
    if decoded is None:
        return None
    sort_key, row_id = decoded
    if sort_key.startswith(ASCENDING_CURSOR_TAG) != ascending:
        raise ValidationError("cursor was issued for the other order")
    return sort_key.removeprefix(ASCENDING_CURSOR_TAG), row_id


#: How deep a search may be paged. Elasticsearch refuses past 10,000 results by
#: default and Google stops near 1,000: the systems built for search cap depth
#: rather than solve it, because relevance is unstable and nobody reads page 40.
#: Here it also stops a public endpoint being asked to count past a million rows.
MAX_SEARCH_OFFSET = 500


def encode_offset_cursor(offset: int) -> str:
    """The position in a ranked result set.

    **A browse cursor replayed here is already refused**, and it needed no kind
    tag to do it: this decodes to an integer and an id cursor holds a UUID, so
    `int()` rejects it. A tag was written first on the belief that it was what
    produced the 422 — a mutation removing it survived, which is how the claim was
    found to be false. Removed rather than kept untestable, following the
    redundant guard deleted from `list_session_events` for the same reason. The
    two tests asserting cross-kind refusal stay: they assert the behaviour, which
    is what matters, and would hold under either mechanism.

    Offset rather than a keyset because a rank is not in the row and is not
    stable — "best match" grows to include quality signals that do not exist yet,
    and a token encoding today's ranking is invalidated the day the formula
    changes. An offset is indifferent to what the ordering is.
    """
    return base64.urlsafe_b64encode(str(offset).encode()).decode()


def _within_cap(offset: int) -> bool:
    """Whether a position is one this endpoint will serve.

    **One predicate, because both directions ask the same question.** The decoder
    refused past the cap from the first commit and the minting side did not ask at
    all, so the last page of a deep search handed out a token the very next
    request rejected — a client following `next_cursor` exactly as the envelope
    documents ended on a 422. Two comparisons against one constant is how that
    happens; the constant being shared is not enough (#8).

    Inclusive at the top: `MAX_SEARCH_OFFSET` is a position that *is* served, not
    the first one refused. `<` here silently drops the last page and looks like
    the fix.
    """
    return 0 <= offset <= MAX_SEARCH_OFFSET


#: Marks a goal-ranked `/mentors` cursor. **A kind tag, where search and browse
#: cursors need none**, because this one must be told apart from a *search*
#: cursor — both are offsets. A search cursor sent without its `q` stays a 422
#: (a client that dropped its query), while a goal cursor must keep paging
#: after the viewer changes: a token that lapses between pages, or a last goal
#: removed in another tab.
GOAL_CURSOR_TAG = "g"


def _raw(cursor: str) -> str:
    try:
        return base64.urlsafe_b64decode(cursor.encode()).decode()
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValidationError("cursor is not a cursor this endpoint issued") from exc


def is_goal_cursor(cursor: str) -> bool:
    """Whether a token is a goal-ranked cursor. Malformed tokens are not — they
    fall through to the decoder that refuses them."""
    try:
        return _raw(cursor).startswith(GOAL_CURSOR_TAG)
    except ValidationError:
        return False


def next_goal_cursor(offset: int) -> str | None:
    """The next goal-ranked page's token, or `None` past the same depth cap."""
    if not _within_cap(offset):
        return None
    return base64.urlsafe_b64encode(f"{GOAL_CURSOR_TAG}{offset}".encode()).decode()


def decode_goal_cursor(cursor: str) -> int:
    """A goal cursor back into a position — the offset decoder's rules exactly,
    by handing it the untagged offset."""
    raw = _raw(cursor)
    if not raw.startswith(GOAL_CURSOR_TAG):
        raise ValidationError("cursor is not a cursor this endpoint issued")
    untagged = base64.urlsafe_b64encode(raw[len(GOAL_CURSOR_TAG) :].encode()).decode()
    return decode_offset_cursor(untagged)


def next_offset_cursor(offset: int) -> str | None:
    """The token for the next page of a search, or `None` because the cap ends it.

    `None` is not an error here — past the cap there genuinely is no next page, so
    the envelope says so in the one field clients already check. Kept apart from
    `encode_offset_cursor`, which stays a pure codec: a test fabricating an
    out-of-range token must not be able to get one from the function the endpoint
    uses, or it proves the decoder against input the encoder can no longer produce.
    """
    return encode_offset_cursor(offset) if _within_cap(offset) else None


def decode_offset_cursor(cursor: str | None) -> int:
    """A search cursor back into a position, or a refusal.

    Refuses an id cursor, a malformed token, a negative offset, and anything past
    `MAX_SEARCH_OFFSET`. All four are client errors and all four are better as a
    422 than as a page that looks right.
    """
    if cursor is None:
        return 0
    try:
        offset = int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, UnicodeDecodeError, binascii.Error) as exc:
        raise ValidationError("cursor is not a cursor this endpoint issued") from exc
    if not _within_cap(offset):
        raise ValidationError(f"a search may not be paged past {MAX_SEARCH_OFFSET} results")
    return offset


def clamp_limit(limit: int | None) -> int:
    """The requested page size, bounded.

    One function rather than a `min()` at each call site: three list endpoints
    with three copies of the bound is three chances for one of them to be wrong,
    and the wrong one is a query nobody notices until it is slow.
    """
    if limit is None:
        return DEFAULT_PAGE_SIZE
    return max(1, min(limit, MAX_PAGE_SIZE))


def storable(value: str) -> str:
    """The same text, minus what this database cannot be given.

    **Two causes, and they fail in different places** — which is why the first
    version of this function was wrong and shipped saying so. A ``str`` Python
    accepts is not the same set as a ``text`` PostgreSQL accepts, and the gap has
    two halves:

    - **``U+0000``** encodes to UTF-8 perfectly well and PostgreSQL then refuses
      the value: ``CharacterNotInRepertoireError``, raised by the server.
    - **An unpaired surrogate** (``U+D800`` to ``U+DFFF``) never reaches the server
      at all. UTF-8 has no encoding for one, so asyncpg raises
      ``UnicodeEncodeError`` while building the message. JSON can carry one —
      ``"\\ud800"`` is well-formed — so a request body is a live route to it.

    Both are **a 500 with a stack trace, on endpoints that take no token at all**,
    and nothing in the gate sees either: the annotation is ``str``, the value is
    bound rather than interpolated, the SQL is correct, and both are legal Python.
    Found by probe, and the second only because the first version of this
    docstring asserted it did not exist — the claim was tested rather than
    believed, and it was false.

    So the rule is not a list of characters. It is **whatever cannot be stored**,
    which the encoder itself defines: encode with the database's own encoding and
    drop what it cannot represent, then drop the one thing it can represent and
    the server still rejects. Every other control character survives, including
    the C0 range, non-characters and astral-plane emoji — all probed, all stored.

    Removed rather than refused, which is this file's existing answer. `Normalised`
    already rewrites what it is given — trims, and turns ``""`` into ``None`` —
    and a base class that quietly repairs whitespace while hard-failing a control
    byte would be two rules wearing one name. No client that means anything sends
    either of these: they come from a scanner, or from something already broken
    upstream.
    """
    return value.encode("utf-8", "ignore").decode("utf-8").replace("\x00", "")


#: The same rule for a query parameter, which reaches no model to be normalised
#: by. Declared as a type rather than called in each dependency, so a fourth text
#: parameter inherits it instead of remembering it — the three that exist were
#: each reachable, and the fourth is the one that would ship.
StorableText = AfterValidator(storable)

#: An email address the service already holds, on its way **out**. Plain text,
#: still published as `format: email`, so generated client types are unchanged.
#:
#: **Not `EmailStr`, deliberately (#321).** That re-validates on output, and a
#: stored address today's validator refuses (a reserved domain such as
#: `example.test`, or a rule tightened after the row was written) turned the
#: owner's own `GET /me` into a 500. Addresses are validated where they are
#: *written*; a read reports what is stored.
StoredEmail = Annotated[str, Field(json_schema_extra={"format": "email"})]

#: An address on its way **in**: checked, then stored in the one lower-case form
#: every address column holds.
WrittenEmail = Annotated[EmailStr, AfterValidator(normalise_email)]

#: A live account's public handle, the one rule every read of it shares (rule 8).
#: Every account has one (#684), so a missing or empty one fails validation
#: loudly instead of becoming a `"None"` link.
Handle = Annotated[
    str,
    Field(
        min_length=1,
        description=(
            "The public profile handle, for `/mentors/{handle}`. Every account has one "
            "(#684): a `user-` placeholder until both names are saved, then one made "
            "from them, final from then on; imported handles are kept. The id "
            "addresses the same profile."
        ),
    ),
]

#: The longest note the team may add to an admin decision (decision 350).
TEAM_NOTE_MAX_LENGTH = 1000


def trimmed(value: object) -> object:
    """A string trimmed, emptied as ``None``; anything else as it came. The one
    rule `Normalised` applies to every field, and `TeamNote` to one."""
    if isinstance(value, str):
        # Before the trim, not after: a value that is *only* a NUL must end up
        # `None` like any other emptied field, rather than a one-character
        # string that passes every length check.
        return storable(value).strip() or None
    return value


#: **The team's note on an admin decision, shown to the person it is about**
#: (decision 350): one rule for every decision that carries one (rule 8).
#: Trimmed, blank is ``null``, 1 to 1000 characters, plain text: stored with
#: its line breaks and never read as HTML (how an email shows them is Loops').
TeamNote = Annotated[
    Annotated[str, Field(max_length=TEAM_NOTE_MAX_LENGTH)] | None,
    BeforeValidator(trimmed),
    Field(
        description=(
            "An optional note from the team, sent in the email about this decision. Plain "
            f"text, trimmed; blank is `null`; 1 to {TEAM_NOTE_MAX_LENGTH} characters."
        ),
    ),
]


class Normalised(BaseModel):
    """Trims every string, and turns an emptied one into ``None``.

    **Declarative, so a new field cannot omit it by nobody thinking about it** —
    the same reasoning `NormalisedEmail` follows for lowercasing, and what ADR
    0016 point 3 means by normalising at the boundary. A form posts `""` for a
    field the user cleared; storing that gives a column holding two different
    spellings of "absent", and every later query has to remember both.

    Runs before validation, so `str | None` fields accept `""` and arrive as
    `None` rather than failing a length check on a value the user did not type.
    """

    @model_validator(mode="before")
    @classmethod
    def _normalise(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data

        return {key: trimmed(value) for key, value in data.items()}


def _published_link(network: SocialNetwork) -> Any:
    def convert(value: object) -> str | None:
        return canonical_social(network, value) if isinstance(value, str) else None

    return convert


_REFUSAL = {
    SocialNetwork.LINKEDIN: "not a LinkedIn profile: give a handle or a linkedin.com/in/ link",
}


def _written_link(network: SocialNetwork) -> Any:
    def convert(value: str | None) -> str | None:
        if value is None:
            return None
        link = canonical_social(network, value)
        if link is None:
            raise ValueError(_REFUSAL[network])
        return link

    return convert


#: A social link as written: a handle or a link on that network, **stored in
#: its canonical `https://` form** and refused (`422`) otherwise (#182).
LinkedInWrite = Annotated[
    str | None, Field(max_length=MAX_LENGTH), AfterValidator(_written_link(SocialNetwork.LINKEDIN))
]

#: A social link as published: **always canonical or `null`**. The same rule
#: the write applies, run again on the way out, so a legacy value stored before
#: the rule existed is never published in a shape the client must parse.
LinkedInRead = Annotated[str | None, BeforeValidator(_published_link(SocialNetwork.LINKEDIN))]


def publish_window_minimum(schema: dict[str, Any]) -> None:
    """Publish `MIN_BOOKING_WINDOW_DAYS` as a booking window's minimum (#311).

    Validation keeps `ge=1`, so a window stored before the minimum existed can
    be resent unchanged; the write dependency enforces the minimum on anything
    new. The published contract is the minimum a client should offer. Set on
    the integer branch, where an optional field's bound lives.
    """
    for branch in schema.get("anyOf", [schema]):
        if branch.get("type") == "integer":
            branch["minimum"] = MIN_BOOKING_WINDOW_DAYS
