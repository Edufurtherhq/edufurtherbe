"""The public mentor profile — who a mentee is choosing between.

**Its own prefix, not `/users/{id}/…`.** That path already carries the
owner-and-admin view of a mentor profile, and a public variant one typo away
from it is the kind of adjacency that gets confused in a hurry. `/mentors/{…}`
also gives discovery its natural home when it arrives, as `GET /mentors`.

**`tags=["public"]`** per settled decision #64, joining `/slots` and
`/session-types`. Three public reads now, one visibility predicate between them.

D20's rule was three clauses — listed, *or* the viewer has a session, *or* the
viewer is an admin. Only the first survives here. A mentee with a session sees
*that session*, which carries the mentor's name since the party identity change;
an admin reads the owner-facing endpoint, which names whose records are being
reviewed.

**One viewer was added back, 2026-09-27: the mentor themself.** A mentor reads
their own profile and reviews in any state, which makes the profile and its
reviews the first responses here that vary by caller — so both send
`Vary: Authorization`, and `Cache-Control: private` whenever a token came with
the request, errors included (`api/per_viewer.py`). `/mentors` itself is
unchanged and still identical for everyone. **And a live admin, 2026-10-26**
(decision 297): the review drawer's "View as mentee" reads a hidden profile in
the public shape.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Response, status

from app.api.deps import (
    MentorPageDep,
    MentorReviewsDep,
    PublicMentorDep,
    ShareRecordedDep,
    SimilarMentorsDep,
    VisitRecordedDep,
)
from app.api.deps.mentors import MAX_AVAILABLE_WITHIN_DAYS, MIN_AVAILABLE_WITHIN_DAYS
from app.api.schemas.common import Page
from app.api.schemas.mentors import (
    MentorPage,
    MentorPublicRead,
    MentorSummaryRead,
    SimilarMentorRead,
)
from app.api.schemas.reviews import MentorReviewRead
from app.domain.similar import SIMILAR_LIMIT

router = APIRouter(prefix="/api/v1/mentors", tags=["public"])


#: The bearer token is optional on the two per-viewer reads. Without the empty
#: alternative, OpenAPI marks it required and generated clients refuse to call
#: a public endpoint anonymously.
OPTIONAL_TOKEN: dict[str, Any] = {"security": [{}, {"HTTPBearer": []}]}


PUBLIC_RESPONSES: dict[int | str, dict[str, str]] = {
    status.HTTP_404_NOT_FOUND: {
        "description": (
            "No such mentor. Covers a handle that is nobody, a user who is not a "
            "mentor, an unapproved or unlisted one, and a soft-deleted profile or "
            "account — indistinguishable on purpose, because telling them apart "
            "says which mentors exist and what state they are in. A mentor who "
            "cannot be booked is not a `404`: see `taking_bookings`."
        )
    },
}


@router.get(
    "",
    response_model=MentorPage,
    summary="Find a mentor",
    openapi_extra=OPTIONAL_TOKEN,
    description=(
        "Every approved, listed mentor. **Mentors taking bookings come first**, "
        "then those who are not (`taking_bookings`); inside each group the order "
        "below applies, newest first by default.\n\n"
        "**Public.** No token — this is the page somebody lands on before they "
        "have an account.\n\n"
        "**Signed in, it is ordered for you.** Send the bearer token when you "
        "have one:\n\n"
        "- With goals (`mentee_goal_needs`), mentors who give more of your goal "
        "offerings come first. Ties are shuffled, but the shuffle is fixed per "
        "user per UTC day, so paging and refreshing are stable.\n"
        "- Without goals, newest first, as for everyone.\n"
        "- With `q`, best match first: a search is ranked by the search.\n"
        "- A signed-in mentor never appears in their own list, and `total` "
        "agrees.\n\n"
        "The order is the server's: don't re-sort on the client. A browse "
        "cursor minted before bookable-first ordering is a `422`; start again "
        "from page 1. Any problem "
        "with the token gives the public list, never an error. Responses send "
        "`Vary: Authorization`, and `Cache-Control: private` when a token came.\n\n"
        "**Listed, not available.** A mentor appears while they are approved "
        "and listed, whether or not they can be booked. Each card's "
        "`taking_bookings` says whether they can: `true` needs an active "
        'offering with a duration and weekly hours; `false` shows "Not taking '
        'bookings". It says nothing about *when* they are free — a mentor '
        "booked solid for a month still appears. Ask "
        "`/users/{id}/availability/slots` for the calendar.\n\n"
        "**`next_available_at`** is when the mentor is next bookable, stored and "
        "refreshed every few minutes (ADR 0029) — a display hint; booking always "
        "reads live slots. It is non-null only when `next_available_state` is "
        "`open`. `none` means nothing free in the booking horizon; `refreshing` "
        "means not recomputed since a booking or hours change — unknown, not "
        "empty.\n\n"
        "**`total`** is how many mentors the request lists across every page, "
        "sent on the first page only and `null` after it.\n\n"
        "**`offering` filters by service offering**, repeatable, any of: "
        "`?offering=a&offering=b` lists mentors who give either, and it narrows "
        "a `q` search to those mentors. Slugs come from "
        "`/api/v1/catalog/service-offerings`; an unknown or retired one is a "
        "`422`. School and degree filters are still to come.\n\n"
        "**`country` filters by where a mentor studied**, repeatable, any of: "
        "`?country=GB&country=CA` lists mentors whose `primary_study_country` is "
        "either. Upper-case ISO 3166-1 alpha-2 codes, as `/api/v1/catalog/countries` "
        "lists them; an unknown one is a `422`. A mentor with none set never "
        "matches. It combines with every other filter and `q`, and `total` counts "
        "with it.\n\n"
        f"**`available_within_days=N` ({MIN_AVAILABLE_WITHIN_DAYS}-{MAX_AVAILABLE_WITHIN_DAYS}) "
        "lists only mentors free in the next "
        "N days**: those whose card says `open` with a `next_available_at` before "
        "now plus N x 24 hours. It reads the stored time, so a `refreshing` "
        "mentor is left out until the next refresh. It combines with every "
        "other filter and `q`, and `total` counts with it.\n\n"
        "`offerings` is what kind of help each mentor gives — the platform "
        "taxonomy, and what matching runs on. What can be *booked* is on the "
        "profile."
    ),
    responses={
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": "The `cursor` was not one this endpoint issued."
        }
    },
)
async def find_mentors(page: MentorPageDep) -> MentorPage:
    # The token is minted in the dependency, which is the only place that knows
    # which mode ran. Deriving it again here from `q` would be one rule in two
    # places, and the copy that drifted would mint the wrong kind.
    rows, _, next_cursor, total = page
    return MentorPage(
        data=[MentorSummaryRead.from_row(row) for row in rows],
        next_cursor=next_cursor,
        total=total,
    )


@router.get(
    "/{handle}",
    response_model=MentorPublicRead,
    summary="A mentor's public profile",
    openapi_extra=OPTIONAL_TOKEN,
    description=(
        "Everything the public may read about one mentor, with what they offer "
        "and what can be booked.\n\n"
        "**Public.** No token is required — a mentee compares mentors before "
        "signing up. A mentor appears while they are approved and listed — the "
        "same mentors `/mentors` lists — whether or not they can be booked. "
        "`taking_bookings` says whether anyone can book them now; when it is "
        "`false` (no active offering, or no weekly hours) the profile still "
        'loads and shows "Not taking bookings".\n\n'
        "**Except to themselves.** With a bearer token, a mentor reads their own "
        "profile in any state — pending, declined or unlisted — and the response "
        "adds `approval_status` and `listing_status`, which nobody else ever "
        "receives, plus `setup_needed` (`session_type`, `weekly_hours`) naming "
        "what stops them taking bookings. An unpublished profile's "
        "`session_types` is empty and its "
        "`next_available_state` is `none`: strangers can book none of it.\n\n"
        "**And to admins.** A caller with a live admin grant also reads any "
        "existing mentor's profile in any state, in the public shape (none of "
        "the owner's fields), for the review screen's preview.\n\n"
        "**`handle` is an id, a slug or a legacy app id.** Every account has a "
        "slug. A legacy app id (`123x456`, the User's or the legacy mentor "
        "record's) is what old profile links carry: it resolves to the same "
        "profile, so a client can redirect to `/mentors/{slug}`. It is accepted, "
        "never returned.\n\n"
        "`session_types` is inlined because a profile page needs it and a second "
        "round trip for a handful of rows is waste. It is read by the same "
        "function that serves `/users/{id}/session-types`, so the two can never "
        "disagree — pass a `session_types[].id` to "
        "`/users/{id}/availability/slots` to see when that offering is free.\n\n"
        "`offerings` is a different thing: the closed platform taxonomy of *what "
        "kind of help* this mentor gives, which is what matching runs on. A "
        "session type is the bookable product."
    ),
    responses=PUBLIC_RESPONSES,
)
async def read_public_mentor(mentor: PublicMentorDep) -> MentorPublicRead:
    return MentorPublicRead.from_row(
        mentor["row"],
        mentor["offerings"],
        mentor["session_types"],
        mentor["education"],
        mentor["scholarships"],
        mentor["languages"],
        mentor["stats"],
        mentor["reviews"],
        guide_countries=mentor["guide_countries"],
        links=mentor["links"],
        can_message=mentor["can_message"],
    )


@router.get(
    "/{handle}/reviews",
    response_model=Page[MentorReviewRead],
    summary="What mentees said about this mentor",
    openapi_extra=OPTIONAL_TOKEN,
    description=(
        "One page of published reviews, newest first.\n\n"
        "**Public**, like the profile it belongs to, and scoped the same way: a "
        "mentor who is unlisted or unapproved answers `404` here exactly as they "
        "do there. One who is not taking bookings is still public.\n\n"
        "**Attribution is a first name and an initial.** The surname is never "
        "sent.\n\n"
        "**A reviewer who has deleted their account stays listed, unnamed.** "
        "The review was earned, so its text, its value and its place in "
        "`reviews.count` stay; every `author_*` field is null and "
        "`author_deleted` is true — label it rather than rendering an empty "
        "byline. So the **unfiltered** list's total always equals the "
        "profile's `reviews.count`.\n\n"
        "**`session_type` says which offering a review was about**, with the "
        "offering's name as it is now. It is null for a migrated review, which "
        "had no link to a session. Pass its `id` as `?session_type=` to list "
        "only reviews of that offering; paging works the same within the "
        "filter.\n\n"
        "**`service_offerings` says what kind of help it was about**: the "
        "platform's service offerings that session type covers, `[]` for a "
        "migrated review. `?offering=<slug>` (repeatable, any of) lists only "
        "reviews about those offerings, with the same slugs and the same `422` "
        "as `GET /mentors?offering=`; it combines with `?session_type=`. For "
        "each slug in the profile's `reviews.review_topics`, its `count` is the "
        "number of reviews this filter pages through.\n\n"
        "`session_value` on a row is that review's own `overall_rating`, or its "
        "`valuable_rating` when it predates the stars, `1..5` — the badge beside "
        "it. The mentor's overall "
        "figures are on the profile, not repeated per row.\n\n"
        "Withdrawn reviews are absent, which is the whole point of withdrawing "
        "one.\n\n"
        "A mentor reads their own reviews with a bearer token whatever state "
        "their profile is in, as on the profile, and so does a live admin."
    ),
    responses={
        status.HTTP_404_NOT_FOUND: {
            "description": "No such mentor, or they are not publicly visible."
        },
        status.HTTP_422_UNPROCESSABLE_CONTENT: {
            "description": (
                "The `cursor` was not one this endpoint issued, `session_type` is not "
                "a UUID, or an `offering` is not a slug the platform offers."
            )
        },
    },
)
async def read_mentor_reviews(page: MentorReviewsDep) -> Page[MentorReviewRead]:
    rows, next_cursor = page
    return Page(data=[MentorReviewRead.from_row(row) for row in rows], next_cursor=next_cursor)


@router.get(
    "/{handle}/similar",
    response_model=Page[SimilarMentorRead],
    summary="Mentors who give the same kind of help",
    description=(
        f"Up to {SIMILAR_LIMIT} listed mentors who share a service offering with this "
        "one, as discovery cards, each with the `shared_offering` that makes "
        "them similar.\n\n"
        "**Public, and served for a hidden mentor too.** A visitor who opens the "
        "link of a mentor who is pending or unlisted cannot see the profile "
        "(`404`), and this page offers similar listed mentors in its place. "
        "Every viewer gets the same answer.\n\n"
        "**Never a `404`.** A handle that is nobody, a deleted mentor, or a user "
        "who is not a mentor is an empty `data`, so this endpoint cannot say which "
        'hidden mentors exist, and a mistyped link gets the same "see other '
        'mentors" state.\n\n'
        "**Ranked** with a card whose `next_available_state` is `open` first, "
        "then mentors taking bookings, then by how many offerings are shared, "
        "delivered sessions, review count, then newest profile. The order is "
        "total, so ties never reshuffle; the first two keys move as times open "
        "and close. Candidates are exactly who `/mentors` lists: approved "
        "and listed, each card carrying `taking_bookings`, never the mentor "
        "themself.\n\n"
        "**An empty `data`** when the mentor gives no offering or nobody "
        "shares one. `next_cursor` is always null: there is no second page."
    ),
)
async def read_similar_mentors(
    similar: SimilarMentorsDep, response: Response
) -> Page[SimilarMentorRead]:
    # The same answer for every viewer, so shared caches may hold it — for a
    # minute, as the featured card does, because the cards' `next_available_*`
    # move every few minutes. A request that brought a token is made `private`
    # by `PerViewerHeadersMiddleware` regardless.
    response.headers["Cache-Control"] = "public, max-age=60"
    return Page(data=[SimilarMentorRead.from_similar(row) for row in similar], next_cursor=None)


def _link_event_responses(refused: str) -> dict[int | str, dict[str, str]]:
    """A link-tracking write's answers besides its `204`: the profile's `404`,
    and the `422` that route's body can earn."""
    return {
        **PUBLIC_RESPONSES,
        status.HTTP_422_UNPROCESSABLE_CONTENT: {"description": refused},
    }


@router.post(
    "/{handle}/visits",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record a visit to a mentor's profile",
    openapi_extra=OPTIONAL_TOKEN,
    description=(
        "Call once when a mentor's public profile page loads (decisions 346, 347). "
        "**Public**: a guest's visit counts. Send the bearer token when you have "
        "one; it only says who is looking.\n\n"
        "**Always `204` for a mentor the read would show**, whether or not "
        "anything was stored:\n\n"
        "- One visit per visitor per mentor per UTC day. A repeat stores nothing, "
        "and the first visit's `via` and `referrer_host` are kept. A visitor is "
        "the signed-in user, or for a guest their address and browser, hashed "
        "with a daily key: nothing that identifies them is stored.\n"
        "- A mentor looking at their own profile is not a visit.\n"
        "- A profile only its owner or an admin may read records nothing.\n"
        "- Past the server's budget, events are dropped.\n\n"
        "**`404` exactly when `GET /mentors/{handle}` is `404`** for an anonymous "
        "caller: the same handles (id, slug or legacy app id), the same live "
        "mentors.\n\n"
        "`via` is the `?via=` the link carried (`copy`, `share` or `invite`) and "
        "`referrer_host` the host of `document.referrer`. Both are optional, "
        "and a value up to 2,048 characters that is not one of these is stored as "
        "null, never refused (longer is a `422`). "
        "In an admin's preview it is refused like any write."
    ),
    responses=_link_event_responses(
        "An unknown field, a hint that is not a string, or one over 2,048 characters."
    ),
)
async def record_visit(_: VisitRecordedDep) -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{handle}/shares",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record a share of a mentor's profile link",
    openapi_extra=OPTIONAL_TOKEN,
    description=(
        "Call when someone copies or shares a mentor's profile link, beside the "
        "client's `link_shared` event, so shares are counted in our own database "
        "too (decisions 346, 347). **Public**, like the visit.\n\n"
        "**Always `204` for a mentor the read would show.** One share per person "
        "per mentor per `method` per UTC day; a repeat stores nothing. Whether the "
        "mentor shared their own profile is decided from the bearer token: `own` "
        "in the body is accepted and ignored. A profile only its owner or an admin "
        "may read records nothing, and past the server's budget events are "
        "dropped. `404` exactly as for a visit; an unknown `method` is a `422`."
    ),
    responses=_link_event_responses("A missing or unknown `method`, or an unknown field."),
)
async def record_share(_: ShareRecordedDep) -> Response:
    return Response(status_code=status.HTTP_204_NO_CONTENT)
