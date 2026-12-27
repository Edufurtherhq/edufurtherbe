"""The public mentor profile, Explore, featured and similar mentors."""

from __future__ import annotations

import datetime as dt
from functools import partial
from typing import Annotated, Any

from fastapi import Depends, Query

from app.api.deps.core import BookingWindowDep, CurrentUserDep, OptionalViewerDep, SessionDep
from app.api.deps.filters import CatalogueKeys, checked_filter
from app.api.deps.offerings import MAX_OFFERING_FILTERS, live_slugs
from app.api.deps.pagination import PageCursor, PageLimit
from app.api.deps.session_types import _with_forms
from app.api.schemas.common import (
    StorableText,
    clamp_limit,
    decode_browse_cursor,
    decode_cursor,
    decode_goal_cursor,
    decode_offset_cursor,
    encode_browse_cursor,
    encode_cursor,
    is_goal_cursor,
    next_goal_cursor,
    next_offset_cursor,
)
from app.core.errors import NO_SUCH_MENTOR, NotFoundError, ValidationError
from app.domain.link_tracking import day_span
from app.domain.mentee_stats import dashboard_windows
from app.domain.mentor_stats import (
    DEFAULT_MONTHS,
    DEFAULT_WINDOW_DAYS,
    MAX_MONTHS,
    MAX_WINDOW_DAYS,
    MIN_MONTHS,
    MIN_WINDOW_DAYS,
    Window,
    month_of,
    month_windows,
    trend_windows,
    year_windows,
)
from app.infra.db.catalogue_store import known_country_codes
from app.infra.db.chat_store import chat_of
from app.infra.db.chat_writer import can_message
from app.infra.db.featured_store import (
    current_featured,
)
from app.infra.db.guide_countries import guide_countries_of
from app.infra.db.link_stats import link_stats
from app.infra.db.mentee_dashboard import mentee_dashboard
from app.infra.db.mentor_dashboard import mentor_monthly_stats, mentor_window_stats
from app.infra.db.mentor_public_store import (
    get_existing_mentor_id,
    get_public_mentor,
)
from app.infra.db.mentor_schools import mentor_schools
from app.infra.db.mentor_search_store import (
    MentorFilters,
    count_mentors,
    mentor_card,
    search_mentors,
    similar_mentors,
)
from app.infra.db.met_mentors import list_met_mentors
from app.infra.db.offerings import has_live_goals, offerings_for
from app.infra.db.profile_store import (
    list_awards,
    list_education,
    list_languages,
)
from app.infra.db.review_stats import mentor_review_stats
from app.infra.db.session_stats import mentor_stats

# `get_session` is aliased: this module already has one, and it is the **database
# session** dependency at line 142. Two callables with that name in one file is a
# collision a reader resolves by scrolling, and the wrong one is a plausible
# mistake rather than an obvious error — `bubble_id` shadowed a local the same
# way in the M4 transform and raised `UnboundLocalError` far from the edit.
from app.infra.db.session_type_store import (
    list_session_types,
)
from app.infra.db.user_links import links_of

# --------------------------------------------------------------------------
# The public mentor profile
# --------------------------------------------------------------------------


async def public_mentor(
    handle: str, session: SessionDep, viewer: OptionalViewerDep, window: BookingWindowDep
) -> dict[str, Any]:
    """One mentor, as a stranger sees them, or a 404 that says nothing about why.

    **Composed rather than re-queried.** The session types come from
    `list_session_types()` — the same function serving `/session-types` — so the
    inlined list and the standalone endpoint cannot drift. It re-checks the
    mentor's visibility, which is a second cheap statement rather than a
    "skip the check" variant, because a guard with a bypass parameter is a guard
    with a bypass.

    `handle` is an id, a legacy app id or a slug, and the store resolves each
    (`by_handle`). It is not a `UUID`
    in the signature for that reason: FastAPI would refuse a slug at the door with
    a 422, which would tell a caller that the id they guessed was well-formed.

    **`viewer` widens it to the owner and to a live admin** (decision 297) — a
    mentor reads their
    own profile in any state (`mentor_is_visible_to`). The lists below are not
    widened: `session_types` is what a stranger can book, so a hidden profile
    shows none, and the mentor's own list is `/me/session-types`.
    """
    row = await get_public_mentor(session, handle, viewer, window=window)
    if row is None:
        raise NotFoundError(NO_SUCH_MENTOR)

    user_id = row["user_id"]
    # A statement per list for one profile, and that is a decision rather than an
    # accident. Each list is a different table with a different scope, so they
    # cannot be one join without a fan-out to unpick in Python; and a profile is
    # a single-resource read a client makes once per page, not per row of a list.
    # The alternative — a round trip per list from the browser — is worse for the same
    # work. `mentor_page` is where a count like this would be a defect.
    return {
        "row": row,
        "offerings": (await offerings_for(session, [user_id])).get(user_id, []),
        # The owner's read calls the same function (decision 276).
        "guide_countries": await guide_countries_of(session, user_id),
        "session_types": await _with_forms(
            session, await list_session_types(session, user_id, window=window)
        ),
        "education": await list_education(session, user_id),
        "scholarships": await list_awards(session, user_id),
        "languages": await list_languages(session, user_id),
        # The same reader as `/me/links`; `get_public_mentor` already decided
        # this mentor may be shown (decision 275).
        "links": await links_of(session, user_id, published=True),
        "stats": await mentor_stats(session, user_id),
        "reviews": await mentor_review_stats(session, user_id),
        # The send's own rule (decision 302): never for a signed-out visitor.
        "can_message": viewer is not None
        and can_message(await chat_of(session, viewer, user_id, dt.datetime.now(dt.UTC))),
    }


#: `available_within_days` runs from one day to two weeks: the window the
#: frontend asked for ("this week"), with room for "next week", and well inside
#: the booking window the stored time is computed over.
MIN_AVAILABLE_WITHIN_DAYS = 1
MAX_AVAILABLE_WITHIN_DAYS = 14


#: An input bound: the 422 comes before a query with a list as long as a URL.
MAX_COUNTRY_FILTERS = 10


async def mentor_page(
    session: SessionDep,
    viewer: OptionalViewerDep,
    window: BookingWindowDep,
    q: Annotated[
        str | None,
        Query(
            description=(
                "Search mentors by name, school, programme or country. Forgiving: a "
                "half-typed word matches as a prefix and a near spelling still finds "
                "them, ranked after exact matches."
            )
        ),
        StorableText,
    ] = None,
    cursor: PageCursor = None,
    limit: PageLimit = None,
    offering: Annotated[
        CatalogueKeys,
        Query(
            max_length=MAX_OFFERING_FILTERS,
            description=(
                "A service-offering slug from `/api/v1/catalog/service-offerings`. "
                "Repeatable, and **any** one matches: "
                "`?offering=a&offering=b` lists mentors who give either. A "
                "`q` search is narrowed to those mentors. An unknown or retired slug is a `422`."
            ),
        ),
    ] = None,
    country: Annotated[
        CatalogueKeys,
        Query(
            max_length=MAX_COUNTRY_FILTERS,
            description=(
                "Where the mentor mainly studied (`primary_study_country`): an "
                "upper-case ISO 3166-1 alpha-2 code, such as `GB`. Repeatable, and "
                "**any** one matches. Combines with every other filter and `q`. An "
                "unknown code is a `422`."
            ),
        ),
    ] = None,
    available_within_days: Annotated[
        int | None,
        Query(
            ge=MIN_AVAILABLE_WITHIN_DAYS,
            le=MAX_AVAILABLE_WITHIN_DAYS,
            description=(
                f"Only mentors with a free time in the next N days, {MIN_AVAILABLE_WITHIN_DAYS} "
                f"to {MAX_AVAILABLE_WITHIN_DAYS} (anything "
                "else is a `422`). Read from each card's stored next free time: a "
                "mentor matches when `next_available_state` is `open` and "
                "`next_available_at` is **before** the time of the request plus N x 24 hours "
                "(a time exactly at that instant does not match). A mentor whose "
                "state is `refreshing` or `none` does not match, so one who was just "
                "booked or changed their hours is left out until the next refresh, "
                "a few minutes later. Combines with `offering` and `q`, and `total` "
                "counts with it. Booking still reads live slots."
            ),
        ),
    ] = None,
) -> tuple[list[dict[str, Any]], bool, str | None, int | None]:
    """One page of bookable mentors, browsing or searching.

    **The mode decides how the token is read**, which is why decoding happens
    here rather than in the store: a browse cursor and a search cursor are both
    opaque base64 and are not interchangeable, so each decoder refuses the
    other's tag and a mixed request is a 422 rather than a confidently wrong
    page.

    The third element of the return is the mode, so the route knows which kind of
    token to mint without re-deriving it from `q` and risking the two disagreeing.
    """
    # Normalised **here and only here**. The store used to strip and test `q`
    # again, so a broken decision in this function was masked by the store's
    # copy quietly doing the right thing — one rule in two places, invisible
    # precisely because the two agreed. Now this decides and the store trusts.
    term = (q or "").strip() or None

    filters = MentorFilters(
        offerings=await live_slugs(session, offering),
        countries=await checked_filter(country, partial(known_country_codes, session), "country"),
        within_days=available_within_days,
    )

    # Counted on the first page only: on the search path the count is a second
    # sequential scan, and a client paging on already has the number.
    total = (
        await count_mentors(
            session,
            q=term,
            filters=filters,
            viewer=viewer,
            window=window,
        )
        if cursor is None
        else None
    )

    # **A signed-in mentee with goals gets the goal ranking** (settled decision
    # #187), keyed on today's UTC date so the tie shuffle holds all day. A
    # search outranks it — that precedence is `search_mentors`'s, which reads
    # `q` first; `term is None` here only skips a goals lookup a search would
    # ignore, so dropping it changes no response (an equivalent mutant).
    goal_day = (
        dt.datetime.now(dt.UTC).date()
        if term is None and viewer is not None and await has_live_goals(session, viewer)
        else None
    )

    # **Once paging has begun, the cursor's kind decides the mode**, not who the
    # viewer is now. A token can lapse between pages, a visitor can sign in, a
    # mentee can add a first goal: re-deciding from the viewer would hand one
    # kind of cursor to the other's decoder and answer a list anyone may read
    # with a 422. A goal cursor continues by offset — goal-ranked if the viewer
    # still has goals, else newest first from that position; a browse
    # cursor continues bookable first, then newest (#220). A *search* cursor
    # without its `q` is still refused: that is a client that dropped its query,
    # not a changed viewer.
    goal_paging = term is None and (
        is_goal_cursor(cursor) if cursor is not None else goal_day is not None
    )
    if goal_paging:
        offset = decode_goal_cursor(cursor) if cursor is not None else 0
        rows, has_more = await search_mentors(
            session,
            window=window,
            limit=clamp_limit(limit),
            offset=offset,
            filters=filters,
            viewer=viewer,
            goal_day=goal_day,
        )
        next_cursor = next_goal_cursor(offset + len(rows)) if has_more else None
        return rows, has_more, next_cursor, total

    # Search pages by offset too — its order is not a column in the row — and
    # shares the depth cap.
    if term is not None:
        offset = decode_offset_cursor(cursor)
        rows, has_more = await search_mentors(
            session,
            window=window,
            limit=clamp_limit(limit),
            q=term,
            offset=offset,
            filters=filters,
            viewer=viewer,
            goal_day=goal_day,
        )
        # `next_offset_cursor`, not `encode_offset_cursor`: past the depth cap
        # there is no next page, and minting one the decoder then refuses ends a
        # deep search on a 422 for a client that followed the envelope exactly.
        next_cursor = next_offset_cursor(offset + len(rows)) if has_more else None
        return rows, has_more, next_cursor, total

    rows, has_more = await search_mentors(
        session,
        window=window,
        limit=clamp_limit(limit),
        after=decode_browse_cursor(cursor),
        filters=filters,
        viewer=viewer,
    )  # `goal_day` is not passed: a browse cursor continues bookable first, then newest.
    next_cursor = (
        encode_browse_cursor(rows[-1]["taking_bookings"], rows[-1]["cursor_id"])
        if has_more and rows
        else None
    )
    return rows, has_more, next_cursor, total


MentorPageDep = Annotated[
    tuple[list[dict[str, Any]], bool, str | None, int | None], Depends(mentor_page)
]

PublicMentorDep = Annotated[dict[str, Any], Depends(public_mentor)]


async def featured_mentor(session: SessionDep, window: BookingWindowDep) -> dict[str, Any] | None:
    """This week's featured mentor as a card, or `None` when nobody is.

    `current_featured` only returns someone still taking bookings — the pick and
    the re-read both filter on `bookable_mentors()` — so a mentor who stopped
    being bookable is replaced rather than shown. `None` too if they stopped
    being visible between the pick and the read.
    """
    mentor = await current_featured(session, now=dt.datetime.now(dt.UTC))
    if mentor is None:
        return None
    return await mentor_card(session, mentor, window=window)


FeaturedMentorDep = Annotated[dict[str, Any] | None, Depends(featured_mentor)]


async def similar_to_mentor(
    handle: str, session: SessionDep, window: BookingWindowDep
) -> list[dict[str, Any]]:
    """Up to `SIMILAR_LIMIT` mentors like this one — whatever state this one is in.

    **Resolved for any existing mentor, live or not** (owner, 2026-09-29,
    superseding #186's 404). A visitor who opens a pending, unlisted or
    unbookable mentor's link lands on a page that cannot show the profile, and
    offers mentors with the same expertise instead. The suggestions themselves
    stay live-only, which `similar_mentors` already guarantees.

    **Nobody is an empty list, not a 404.** Answering `NO_SUCH_MENTOR` for an
    unknown handle while answering a hidden one would tell anyone which hidden
    mentors exist; an empty list is also the "see other mentors" state a
    mistyped link should get. The same answer for every viewer, so it stays
    shareable-cacheable.
    """
    mentor = await get_existing_mentor_id(session, handle)
    if mentor is None:
        return []
    return await similar_mentors(session, mentor, window=window)


SimilarMentorsDep = Annotated[list[dict[str, Any]], Depends(similar_to_mentor)]


#: The schools strip's bounds (decision 307).
DEFAULT_SCHOOLS = 5
MAX_SCHOOLS = 20


async def schools_of_mentors(
    session: SessionDep,
    limit: Annotated[int, Query(ge=1, le=MAX_SCHOOLS)] = DEFAULT_SCHOOLS,
) -> list[dict[str, Any]]:
    """The schools bookable mentors come from, most mentors first."""
    return await mentor_schools(session, limit=limit)


MentorSchoolsDep = Annotated[list[dict[str, Any]], Depends(schools_of_mentors)]


# --------------------------------------------------------------------------
# Your own dashboard figures: as a mentor (decision 246), as a mentee (249)
# --------------------------------------------------------------------------


async def mentor_stats_windows(
    window_days: Annotated[
        int | None,
        Query(
            ge=MIN_WINDOW_DAYS,
            le=MAX_WINDOW_DAYS,
            description=(
                f"Window length in days, {MIN_WINDOW_DAYS}-{MAX_WINDOW_DAYS}, "
                f"{DEFAULT_WINDOW_DAYS} when neither it nor `year` is given. "
                "`current` ends now; `previous` is the same length before it."
            ),
        ),
    ] = None,
    year: Annotated[
        int | None,
        Query(
            description=(
                "A UTC calendar year instead of `window_days` (decision 257): "
                "`current` is that year, to its end; `previous` the year before. "
                "From four years before the current one to the current one, the "
                "years the monthly chart shows whole; not combined with "
                "`window_days`."
            ),
        ),
    ] = None,
) -> tuple[Window, Window]:
    """The current window and the one before it, from `window_days` or `year`:
    the one window parameter of a mentor's own figures (decisions 246, 257,
    353), so every endpoint that takes it reads it alike."""
    now = dt.datetime.now(dt.UTC)
    if year is None:
        return trend_windows(now, window_days or DEFAULT_WINDOW_DAYS)
    if window_days is not None:
        raise ValidationError("give `year` or `window_days`, not both")
    try:
        return year_windows(now, year)
    except ValueError as error:
        raise ValidationError(str(error)) from error


MentorStatsWindowsDep = Annotated[tuple[Window, Window], Depends(mentor_stats_windows)]


def this_month() -> Window:
    """The UTC calendar month now is in, `[the 1st, the next 1st)`: the month
    the monthly chart and Mentee Home use."""
    return month_of(dt.datetime.now(dt.UTC))


ThisMonthDep = Annotated[Window, Depends(this_month)]


async def own_mentor_stats(
    user: CurrentUserDep, session: SessionDep, windows: MentorStatsWindowsDep, month: ThisMonthDep
) -> dict[str, Any]:
    """The caller's figures over two adjacent windows and this calendar month,
    all three in one statement. Scoped to the caller in every statement; a
    non-mentor reads zeros and nulls, as `/me/session-types` answers one with
    an empty page. The streak (decision 250) is the same on every row."""
    current, previous, this = await mentor_window_stats(session, user["id"], [*windows, month])
    return {
        "window_days": (windows[0].until - windows[0].since).days,
        "current_streak": current["current_streak"],
        "current": current,
        "previous": previous,
        "this_month": this,
    }


OwnMentorStatsDep = Annotated[dict[str, Any], Depends(own_mentor_stats)]


async def own_link_stats(
    user: CurrentUserDep, session: SessionDep, windows: MentorStatsWindowsDep
) -> dict[str, Any]:
    """The caller's profile link figures over the same two windows (decision
    353). Scoped to the caller in the statement; anyone whose profile nobody
    has visited or shared, a mentee included, reads zeros."""
    spans = [day_span(window) for window in windows]
    current, previous = await link_stats(session, user["id"], spans)
    return {
        "window_days": (spans[0].until - spans[0].since).days,
        "current": current,
        "previous": previous,
    }


OwnLinkStatsDep = Annotated[dict[str, Any], Depends(own_link_stats)]


async def met_mentors_page(
    user: CurrentUserDep,
    session: SessionDep,
    window: BookingWindowDep,
    cursor: PageCursor = None,
    limit: PageLimit = None,
) -> tuple[list[dict[str, Any]], str | None]:
    """One page of the mentors the caller has met (decision 248). The caller is
    the only subject, so there is nothing to authorize; somebody who has met
    nobody, or is not a mentee, reads an empty page.

    The token is minted beside the decode, as `own_reviews_page` does.
    """
    rows, has_more = await list_met_mentors(
        session,
        user["id"],
        now=dt.datetime.now(dt.UTC),
        window=window,
        limit=clamp_limit(limit),
        cursor=decode_cursor(cursor),
    )
    if not (has_more and rows):
        return rows, None
    last = rows[-1]
    return rows, encode_cursor(last["last_session_at"].isoformat(), last["id"])


MetMentorsDep = Annotated[tuple[list[dict[str, Any]], str | None], Depends(met_mentors_page)]


async def own_mentor_monthly_stats(
    user: CurrentUserDep,
    session: SessionDep,
    months: Annotated[
        int,
        Query(
            ge=MIN_MONTHS,
            le=MAX_MONTHS,
            description=(
                f"How many UTC calendar months, {MIN_MONTHS}-{MAX_MONTHS}, ending with this one."
            ),
        ),
    ] = DEFAULT_MONTHS,
) -> dict[str, Any]:
    """The caller's figures per month (decision 247). Scoped to the caller in
    the statement; a non-mentor reads zeros, as for `own_mentor_stats`."""
    windows = month_windows(dt.datetime.now(dt.UTC), months)
    return {"months": months, "series": await mentor_monthly_stats(session, user["id"], windows)}


OwnMentorMonthlyStatsDep = Annotated[dict[str, Any], Depends(own_mentor_monthly_stats)]


async def own_mentee_stats(user: CurrentUserDep, session: SessionDep) -> dict[str, Any]:
    """The caller's figures as a mentee (decision 249). Scoped to the caller in
    every statement; anyone with no sessions received reads zeros."""
    return await mentee_dashboard(session, user["id"], dashboard_windows(dt.datetime.now(dt.UTC)))


OwnMenteeStatsDep = Annotated[dict[str, Any], Depends(own_mentee_stats)]
