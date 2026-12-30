"""What a mentor's reviews add up to, and the list they add up from.

Three surfaces read the same rows: the profile block, the public list, and the
discovery card. They agree because they share one `published()` predicate — and
the tests that matter here are the ones that would fail if they stopped.

**The percentage is the API's, not the client's**, so both the average and the
percentage are published and pinned to each other. `test_the_percentage_is_the_
average_scaled` is that pin, and it recomputes with `ROUND_HALF_UP` rather than
Python's `round()`: PostgreSQL rounds halves away from zero and Python rounds
them to even, so `round(2.5)` is 3 in one and 2 in the other. A drift test that
used the wrong rounding would itself be the drift.
"""

from __future__ import annotations

import datetime as dt
from decimal import ROUND_HALF_UP, Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from tests.integration.factories import add_session_type, make_public_mentor
from tests.integration.helpers.api_mentor_reviews import Profile, a_profile

from app.infra.db.review_stats import published

pytestmark = [pytest.mark.db, pytest.mark.asyncio]


def scaled(values: list[int], high: int) -> int:
    """What the API should publish, rounded the way PostgreSQL rounds."""
    mean = Decimal(sum(values)) / Decimal(len(values))
    return int((mean * 100 / high).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@pytest_asyncio.fixture
async def profile(db_engine: AsyncEngine, api_client: httpx.AsyncClient) -> Profile:
    return await a_profile(db_engine, api_client)


# --------------------------------------------------------------------------
# An unreviewed mentor — zero for the count, null for every ratio
# --------------------------------------------------------------------------


async def test_a_mentor_nobody_has_reviewed_counts_zero(profile: Profile) -> None:
    """**Zero and null in one response, and the split is the rule.**

    A count over no rows *is* nought — `completed_sessions` records why a
    nullable count is worse: every client writes the same coalesce and "no data"
    stops being distinguishable from "none yet".

    A ratio over no rows is unknown. Rendering a new mentor as nought out of five
    would be a lie the card cannot take back, which is exactly what
    `attendance_rate` means by *"zero percent says never shows up"*.
    """
    block = await profile.block()

    assert block["count"] == 0
    assert block["session_value"] is None
    assert block["recommended_percent"] is None
    assert block["communication_rating"]["average"] is None
    assert block["communication_rating"]["percent"] is None


async def test_an_unreviewed_card_carries_the_same_split(profile: Profile) -> None:
    card = await profile.card()

    assert card["review_count"] == 0
    assert card["session_value"] is None


# --------------------------------------------------------------------------
# The figures
# --------------------------------------------------------------------------


async def test_the_block_counts_published_reviews(profile: Profile) -> None:
    await profile.reviewed()
    await profile.reviewed(days_ago=2)

    assert (await profile.block())["count"] == 2


async def test_the_percentage_is_the_average_scaled(profile: Profile) -> None:
    """**The pin that stops the client owning the mapping.**

    Both figures are published, so a client never divides by three itself — and
    this asserts they agree. Register question 2 settled the formula as
    `mean / max`, from the display showing `97% Recommended` over three reviews:
    no promoter fraction of three people yields 97%, and a normalised
    `(v-1)/(max-1)` would render 96%.
    """
    ratings = [1, 2, 3]
    for index, rating in enumerate(ratings):
        await profile.reviewed(communication=rating, days_ago=index + 1)

    block = await profile.block()

    assert block["communication_rating"]["average"] == pytest.approx(2.0)
    assert block["communication_rating"]["percent"] == scaled(ratings, 3)


async def test_the_recommend_figure_is_a_percentage_of_ten(profile: Profile) -> None:
    scores = [8, 10, 9]
    for index, score in enumerate(scores):
        await profile.reviewed(nps=score, days_ago=index + 1)

    assert (await profile.block())["recommended_percent"] == scaled(scores, 10)


async def test_would_recommend_counts_the_reviews_scoring_eight_or_more(
    profile: Profile,
) -> None:
    """ "N in 10 would recommend": the share of reviews scoring **8 or more** out
    of 10 (#194), not the average — 7 does not count, 8 does."""
    for index, score in enumerate([10, 9, 8, 7, 3]):
        await profile.reviewed(nps=score, days_ago=index + 1)

    # 3 of 5 score 8+: 6 in 10.
    assert (await profile.block())["would_recommend_in_10"] == 6


async def test_would_recommend_rounds_half_away_from_zero(profile: Profile) -> None:
    """1 of 4 is 2.5 in 10, which must read 3: half away from zero, as every
    other figure on the block rounds. Banker's rounding would say 2."""
    for index, score in enumerate([9, 2, 2, 2]):
        await profile.reviewed(nps=score, days_ago=index + 1)

    assert (await profile.block())["would_recommend_in_10"] == 3


async def test_would_recommend_is_null_with_no_reviews(profile: Profile) -> None:
    assert (await profile.block())["would_recommend_in_10"] is None


async def test_a_withdrawn_review_is_not_counted_for_recommending(profile: Profile) -> None:
    await profile.reviewed(nps=10, days_ago=1)
    await profile.reviewed(nps=2, days_ago=2, withdrawn=True)

    assert (await profile.block())["would_recommend_in_10"] == 10


async def test_session_value_is_the_mean_out_of_five(profile: Profile) -> None:
    """`5/5 Session Value` on the profile, and the same number on the card."""
    for index, value in enumerate([5, 4, 5]):
        await profile.reviewed(valuable=value, days_ago=index + 1)

    block = await profile.block()

    assert block["session_value"] == pytest.approx(4.67, abs=0.01)
    assert (await profile.card())["session_value"] == pytest.approx(4.67, abs=0.01)


async def test_the_four_questions_are_each_their_own_figure(profile: Profile) -> None:
    """A copy-paste in the aggregate would make all four the same number."""
    await profile.reviewed(communication=3, knowledge=1, practicality=2, support=3)

    block = await profile.block()

    assert block["communication_rating"]["percent"] == scaled([3], 3)
    assert block["knowledge_rating"]["percent"] == scaled([1], 3)
    assert block["practicality_rating"]["percent"] == scaled([2], 3)
    assert block["support_rating"]["percent"] == scaled([3], 3)


async def test_the_floor_of_the_scale_is_thirty_three_percent(profile: Profile) -> None:
    """Register question 2, asserted rather than assumed.

    "Poor" is the floor of a three-point scale, not zero — the scale has no
    zero, and `1/3` is what the app's own `mean/max` scaling produces.
    """
    await profile.reviewed(communication=1)

    assert (await profile.block())["communication_rating"]["percent"] == 33


# --------------------------------------------------------------------------
# Withdrawal, and the one predicate all three surfaces share
# --------------------------------------------------------------------------


async def test_a_withdrawn_review_moves_no_average(profile: Profile) -> None:
    await profile.reviewed(valuable=5)
    await profile.reviewed(valuable=1, withdrawn=True, days_ago=2)

    block = await profile.block()

    assert block["count"] == 1
    assert block["session_value"] == pytest.approx(5.0)


async def test_a_withdrawn_review_is_off_the_list(profile: Profile) -> None:
    await profile.reviewed(text_body="Published.")
    await profile.reviewed(text_body="Taken down.", withdrawn=True, days_ago=2)

    body = await profile.listed()

    assert [row["public_review"] for row in body["data"]] == ["Published."]


async def test_session_value_reads_older_reviews_through_valuable(profile: Profile) -> None:
    """**Below five overall ratings, every review counts once** — as its
    `overall_rating` if it has one, its `valuable_rating` if not."""
    await profile.reviewed(overall=5, valuable=1, days_ago=1)
    await profile.reviewed(valuable=3, days_ago=2)

    assert (await profile.block())["session_value"] == pytest.approx(4.0)
    assert (await profile.card())["session_value"] == pytest.approx(4.0)


async def test_four_overall_ratings_still_blend(profile: Profile) -> None:
    """The edge's lower side: `(4 * 5 + 1) / 5`, not `5`."""
    for index in range(4):
        await profile.reviewed(overall=5, valuable=2, days_ago=index + 1)
    await profile.reviewed(valuable=1, days_ago=9)

    assert (await profile.block())["session_value"] == pytest.approx(4.2)
    assert (await profile.card())["session_value"] == pytest.approx(4.2)


async def test_from_five_overall_ratings_only_they_count(profile: Profile) -> None:
    """The edge itself: five overall ratings and the old reviews drop out."""
    for index in range(5):
        await profile.reviewed(overall=4, valuable=1, days_ago=index + 1)
    await profile.reviewed(valuable=1, days_ago=9)

    block = await profile.block()

    assert block["session_value"] == pytest.approx(4.0)
    assert block["count"] == 6
    assert (await profile.card())["session_value"] == pytest.approx(4.0)


async def test_a_withdrawn_overall_rating_does_not_reach_the_threshold(profile: Profile) -> None:
    for index in range(4):
        await profile.reviewed(overall=5, valuable=2, days_ago=index + 1)
    await profile.reviewed(overall=5, valuable=2, withdrawn=True, days_ago=8)
    await profile.reviewed(valuable=1, days_ago=9)

    assert (await profile.block())["session_value"] == pytest.approx(4.2)


async def test_each_row_carries_its_overall_rating_and_value(profile: Profile) -> None:
    await profile.reviewed(overall=5, valuable=2, days_ago=1)
    await profile.reviewed(valuable=3, days_ago=2)

    rows = (await profile.listed())["data"]

    assert sorted(
        ((r["overall_rating"], r["session_value"]) for r in rows), key=lambda pair: pair[1]
    ) == [(None, 3), (5, 5)]


async def test_the_card_and_the_profile_agree(profile: Profile) -> None:
    """**One predicate, three readers, and this is the test that says so.**

    The card and the profile answer from different queries — a narrow lateral and
    a wide one — so nothing but `published()` keeps them consistent. A divergence
    would show a mentee one rating on the results page and another on the profile
    they clicked through to.
    """
    for index, value in enumerate([5, 3, 4]):
        await profile.reviewed(valuable=value, days_ago=index + 1)
    await profile.reviewed(valuable=1, withdrawn=True, days_ago=9)

    card, block = await profile.card(), await profile.block()

    assert card["review_count"] == block["count"] == 3
    assert card["session_value"] == pytest.approx(block["session_value"])


# --------------------------------------------------------------------------
# The dated list
# --------------------------------------------------------------------------


async def test_the_list_is_newest_first(profile: Profile) -> None:
    """The id is the cursor and the order — ADR 0016's base case, because a
    UUIDv7 is time-ordered and a separate sort key would be the same fact
    twice."""
    first = await profile.reviewed(text_body="Earlier.", days_ago=9)
    second = await profile.reviewed(text_body="Later.", days_ago=1)

    body = await profile.listed()

    assert [row["id"] for row in body["data"]] == [second, first]


async def test_the_author_is_a_first_name_and_an_initial(profile: Profile) -> None:
    """**The surname is never sent, and is never selected either.**

    `left(last_name, 1)` runs in SQL, so the column does not reach the
    application at all — a read model that dropped it would still have fetched
    it, and the next field added would find it sitting there.
    """
    await profile.reviewed(author_name=("Fauziyah", "Fashola"))

    row = (await profile.listed())["data"][0]

    assert row["author_first_name"] == "Fauziyah"
    assert row["author_last_initial"] == "F"
    assert "Fashola" not in str(row)


async def test_the_author_carries_their_institution(profile: Profile) -> None:
    """From the same lateral the discovery card uses for a mentor's own degree,
    pointed at the reviewer instead."""
    await profile.reviewed(institution="York St John university")

    assert (await profile.listed())["data"][0]["author_institution"] == "York St John university"


async def test_a_reviewer_without_an_institution_still_appears(profile: Profile) -> None:
    """Outer, not inner: a review is content, and a reviewer who never filled in
    their education is not a reason to hide what they wrote."""
    await profile.reviewed(institution=None)

    row = (await profile.listed())["data"][0]

    assert row["author_institution"] is None
    assert row["public_review"]


async def test_each_row_carries_its_own_session_value(profile: Profile) -> None:
    """The `4/5 Session value` badge beside a review is that review's answer,
    not the mentor's average."""
    await profile.reviewed(valuable=4)

    assert (await profile.listed())["data"][0]["session_value"] == 4


async def test_the_platform_feedback_never_reaches_the_list(profile: Profile) -> None:
    await profile.reviewed()

    row = (await profile.listed())["data"][0]

    assert set(row) == {
        "id",
        "created_at",
        "public_review",
        "overall_rating",
        "session_value",
        "author_first_name",
        "author_last_initial",
        "author_institution",
        "author_deleted",
        "session_type",
        "service_offerings",
    }


async def test_the_list_pages(profile: Profile) -> None:
    for index in range(3):
        await profile.reviewed(text_body=f"Number {index}.", days_ago=index + 1)

    first = await profile.listed("?limit=2")
    second = await profile.listed(f"?limit=2&cursor={first['next_cursor']}")

    assert len(first["data"]) == 2
    assert first["next_cursor"] is not None
    assert len(second["data"]) == 1
    assert second["next_cursor"] is None


async def test_an_unknown_mentor_is_not_found(profile: Profile) -> None:
    """`404` rather than an empty page. *No such mentor* and *a mentor with
    nothing to show* are different answers, and a client renders them
    differently."""
    response = await profile.client.get(f"/api/v1/mentors/{uuid4()}/reviews")

    assert response.status_code == 404


async def test_a_paused_mentor_hides_their_reviews_too(profile: Profile) -> None:
    """Scoped by the same `mentor_is_public()` pair the profile uses.

    A second visibility clause is what `mentor_public_store`'s own docstring
    warns about — *"the second lookup path is where a visibility clause goes
    missing"* — so this asserts the list moves with the profile rather than
    having its own idea of who is visible.
    """
    await profile.reviewed()
    async with profile.engine.begin() as conn:
        await conn.execute(
            text("UPDATE mentor_profiles SET listing_status = 'unlisted' WHERE user_id = :m"),
            {"m": profile.mentor},
        )

    response = await profile.client.get(f"/api/v1/mentors/{profile.mentor}/reviews")

    assert response.status_code == 404


async def test_the_list_needs_no_token(profile: Profile) -> None:
    """Public, like the profile it belongs to — a mentee compares mentors before
    signing up."""
    await profile.reviewed()

    response = await profile.client.get(f"/api/v1/mentors/{profile.mentor}/reviews")

    assert response.status_code == 200


async def test_a_review_of_a_different_mentor_is_not_listed(profile: Profile) -> None:
    """`published()` scopes on `reviewed_for`, and this is the test that would
    fail if it stopped."""
    await profile.reviewed(text_body="Mine.")
    other = await make_public_mentor(profile.engine, uuid4().hex[:8])
    elsewhere = Profile(profile.engine, profile.client, other, profile.offering)
    await elsewhere.reviewed(text_body="Somebody else's.")

    body = await profile.listed()

    assert [row["public_review"] for row in body["data"]] == ["Mine."]


async def test_the_dates_are_what_a_client_renders(profile: Profile) -> None:
    """`created_at`, not `updated_at`: the profile is a dated list of when things
    were said, and an edit inside the ten-minute window does not restate them."""
    await profile.reviewed()

    row = (await profile.listed())["data"][0]

    assert dt.datetime.fromisoformat(row["created_at"])


# --------------------------------------------------------------------------
# The rounding, at a tie — the case the original pin could not reach
# --------------------------------------------------------------------------


async def test_a_tie_rounds_away_from_zero(profile: Profile) -> None:
    """**The bug the first version of this pin was blind to.**

    Eight ratings summing to 15 average `1.875`, which scales to exactly `62.5`.
    A Python `100.0` in the expression makes the whole arithmetic `float8`, and
    `round(float8)` is `rint()` — half **to even**, so it published `62` while
    this module's docstring, the CHANGELOG and the drift test all promised half
    **away from zero**, which is `63`.

    The original fixture data (`[1, 2, 3]`) can never land on a tie, so the pin
    passed against a value it did not test. This is the case that fails without
    the `Numeric` cast.
    """
    ratings = [1, 1, 1, 1, 2, 3, 3, 3]
    for index, rating in enumerate(ratings):
        await profile.reviewed(communication=rating, days_ago=index + 1)

    block = await profile.block()

    assert block["communication_rating"]["average"] == pytest.approx(1.88, abs=0.01)
    assert block["communication_rating"]["percent"] == 63, "62 means the arithmetic went float"


async def test_the_recommend_figure_ties_the_same_way(profile: Profile) -> None:
    """Four scores summing to 5 average `1.25`, which scales to exactly `12.5`."""
    for index, score in enumerate([1, 1, 1, 2]):
        await profile.reviewed(nps=score, days_ago=index + 1)

    assert (await profile.block())["recommended_percent"] == 13


# --------------------------------------------------------------------------
# Who stays named on a public page
# --------------------------------------------------------------------------


async def delete_reviewers_of(profile: Profile) -> None:
    async with profile.engine.begin() as conn:
        await conn.execute(
            text(
                "UPDATE users SET deleted_at = now() WHERE id IN "
                "(SELECT reviewed_by FROM reviews WHERE reviewed_for = :m)"
            ),
            {"m": profile.mentor},
        )


async def test_a_deleted_reviewers_review_stays_without_their_identity(profile: Profile) -> None:
    """**A tokenless endpoint, so this is what "deleted" has to mean.**

    The review is earned: its words and its value stay on the mentor's page,
    and in the count. The reviewer's identity goes — no name, no initial, no
    institution — and `author_deleted` says so, so a client can label it rather
    than render an empty byline. `predicates.LIVE` is still what decides it.
    """
    await profile.reviewed(
        author_name=("Fauziyah", "Fashola"),
        institution="University of Lagos",
        text_body="Still here.",
        valuable=4,
    )
    await delete_reviewers_of(profile)

    (row,) = (await profile.listed())["data"]

    assert row["public_review"] == "Still here."
    assert row["session_value"] == 4
    assert row["author_deleted"] is True
    assert row["author_first_name"] is None
    assert row["author_last_initial"] is None
    assert row["author_institution"] is None


async def test_a_live_reviewer_is_still_named(profile: Profile) -> None:
    await profile.reviewed(author_name=("Fauziyah", "Fashola"), institution="University of Lagos")

    (row,) = (await profile.listed())["data"]

    assert row["author_deleted"] is False
    assert (row["author_first_name"], row["author_last_initial"]) == ("Fauziyah", "F")
    assert row["author_institution"] == "University of Lagos"


async def test_the_count_matches_the_list_when_a_reviewer_is_deleted(profile: Profile) -> None:
    """The asymmetry this change removes: the count kept a deleted reviewer's
    review and the list dropped it, so a client paging the list never reached
    the number in the header."""
    await profile.reviewed(author_name=("Gone", "Soon"))
    await delete_reviewers_of(profile)
    await profile.reviewed(author_name=("Still", "Here"))

    listed = (await profile.listed())["data"]

    assert (await profile.block())["count"] == len(listed) == 2
    assert [row["author_deleted"] for row in listed] == [False, True]


@pytest.mark.parametrize(
    ("surname", "initial"), [("", None), ("  ", None), (" Fashola", "F"), ("Fashola", "F")]
)
async def test_an_empty_surname_yields_no_initial(
    profile: Profile, surname: str, initial: str | None
) -> None:
    """`left('', 1)` is `''`, not null, and a client concatenating renders
    "Fauziyah ." — the migrated rows do not pass through the boundary that turns
    an emptied string into null."""
    await profile.reviewed(author_name=("Fauziyah", surname))

    row = (await profile.listed())["data"][0]

    assert row["author_last_initial"] == initial


# --------------------------------------------------------------------------
# The predicate, and the index it is a second copy of
# --------------------------------------------------------------------------


async def test_a_mentee_directed_review_enters_no_mentor_figure(profile: Profile) -> None:
    """`published()`'s role clause, exercised rather than assumed.

    Every test above writes rows that take the column default, so removing
    `reviewed_for_role == MENTOR` from `published()` left the whole suite green
    while the model docstring called the clause load-bearing — *"a
    mentee-directed one must not enter it at all"*.
    """
    await profile.reviewed(valuable=5)
    review = await profile.reviewed(valuable=1, days_ago=4)
    async with profile.engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET reviewed_for_role = 'mentee' WHERE id = :i"),
            {"i": review},
        )

    block = await profile.block()

    assert block["count"] == 1
    assert block["session_value"] == pytest.approx(5.0)
    assert [row["id"] for row in (await profile.listed())["data"]] != [review]


async def test_the_predicate_and_its_index_still_agree(db_engine: AsyncEngine) -> None:
    """**Non-negotiable #8's pin for the one copy that cannot be removed.**

    `published()` and `ix_reviews_mentor_valuable`'s partial predicate are the
    same rule in two places — a Python expression and a `WHERE` inside an index
    definition, which no linter can bind to each other. Drift does not fail
    anything: every query still answers, just by reading the table.
    """
    async with db_engine.connect() as conn:
        definition = str(
            (
                await conn.execute(
                    text(
                        "SELECT indexdef FROM pg_indexes "
                        "WHERE indexname = 'ix_reviews_mentor_valuable'"
                    )
                )
            ).scalar_one()
        )
    compiled = str(
        published(text("'00000000-0000-0000-0000-000000000000'")).compile(
            compile_kwargs={"literal_binds": True}
        )
    )

    for clause in ("deleted_at IS NULL", "reviewed_for_role = 'mentor'"):
        assert clause in definition, f"the index no longer says {clause}"
    assert "deleted_at IS NULL" in compiled
    assert "reviewed_for_role = 'mentor'" in compiled


async def test_a_malformed_cursor_is_refused(profile: Profile) -> None:
    """`422`, and it is in the OpenAPI document rather than a surprise.

    Treating a bad cursor as "start again" answers a paging bug with page one
    forever, which looks like working software and loses rows.
    """
    response = await profile.client.get(
        f"/api/v1/mentors/{profile.mentor}/reviews?cursor=not-a-cursor"
    )

    assert response.status_code == 422


async def test_a_migrated_review_sorts_by_when_it_was_written(profile: Profile) -> None:
    """**The inversion PR 5 would otherwise ship, pinned before it can.**

    The loader mints `uuid_generate_v7()` at load time and backfills `created_at`
    from Bubble, so a legacy review gets a *new* id and an *old* date. Ordered on
    the id — tempting, because a UUIDv7 is time-ordered — it would sit at the top
    of "newest first" with a three-year-old date beside it.

    This test writes exactly that shape: the migrated row is inserted last, so it
    holds the highest id, and carries the oldest `created_at`.
    """
    await profile.reviewed(text_body="Written last week.")
    migrated = await profile.reviewed(text_body="Migrated from Bubble.", days_ago=9)
    async with profile.engine.begin() as conn:
        await conn.execute(
            text("UPDATE reviews SET created_at = now() - interval '3 years' WHERE id = :i"),
            {"i": migrated},
        )

    rows = (await profile.listed())["data"]

    assert [row["public_review"] for row in rows] == [
        "Written last week.",
        "Migrated from Bubble.",
    ], "the list is ordered by when the review was written, not by when the row was inserted"


async def test_paging_follows_the_same_order(profile: Profile) -> None:
    """The cursor is the two-part form, so it has to page on the same key it sorts on.

    A one-part id cursor against a `created_at` sort skips or repeats rows the
    moment the two disagree — which is precisely what the migrated rows do.
    """
    for index in range(3):
        await profile.reviewed(text_body=f"Number {index}.", days_ago=index + 1)

    first = await profile.listed("?limit=2")
    second = await profile.listed(f"?limit=2&cursor={first['next_cursor']}")

    seen = [row["public_review"] for row in first["data"] + second["data"]]

    # Newest *written* first, so insertion order reversed — `days_ago` moves the
    # session, not the review, which is the distinction this whole ordering is about.
    assert seen == ["Number 2.", "Number 1.", "Number 0."]
    assert second["next_cursor"] is None


# --------------------------------------------------------------------------
# The topic — which of the mentor's offerings a review was about
# --------------------------------------------------------------------------


async def test_each_review_carries_the_offering_it_was_about(profile: Profile) -> None:
    await profile.reviewed()

    (row,) = (await profile.listed())["data"]

    assert row["session_type"]["id"] == str(profile.offering)
    assert row["session_type"]["name"].startswith("CV review")


async def test_a_migrated_review_has_no_topic(profile: Profile) -> None:
    """The legacy review type has no session, so nothing says what it was about."""
    await profile.reviewed(legacy=True)

    (row,) = (await profile.listed())["data"]

    assert row["session_type"] is None


async def test_the_list_filters_to_one_offering(profile: Profile) -> None:
    other = await add_session_type(profile.engine, profile.mentor, name="Interview prep")
    mine = await profile.reviewed(text_body="About the CV.")
    await profile.reviewed(session_type=other, text_body="About the interview.")
    # A migrated review has no topic, so it belongs under none of them, not
    # under every one, which "keep the legacy rows" would be an easy edit away.
    await profile.reviewed(legacy=True, text_body="From before sessions were linked.")

    rows = (await profile.listed(f"?session_type={profile.offering}"))["data"]

    assert [row["id"] for row in rows] == [mine]


async def test_the_filtered_list_pages_within_the_filter(profile: Profile) -> None:
    """The cursor is the sort key alone, so page two must still apply the filter
    — a filter the cursor forgets is the bug that only shows on page two."""
    other = await add_session_type(profile.engine, profile.mentor, name="Essay review")
    older = await profile.reviewed(days_ago=5)
    await profile.reviewed(session_type=other, days_ago=3)
    newer = await profile.reviewed(days_ago=1)
    query = f"?session_type={profile.offering}&limit=1"

    first = await profile.listed(query)
    second = await profile.listed(f"{query}&cursor={first['next_cursor']}")

    assert [row["id"] for row in first["data"]] == [newer]
    assert [row["id"] for row in second["data"]] == [older]
    assert second["next_cursor"] is None


async def test_an_offering_with_no_reviews_is_an_empty_page(profile: Profile) -> None:
    await profile.reviewed()

    body = await profile.listed(f"?session_type={uuid4()}")

    assert body["data"] == []


async def test_a_malformed_offering_id_is_refused(profile: Profile) -> None:
    response = await profile.client.get(
        f"/api/v1/mentors/{profile.mentor}/reviews?session_type=cv-review"
    )

    assert response.status_code == 422


async def test_a_retired_offering_still_names_its_reviews(profile: Profile) -> None:
    """Deleting an offering does not change what an old session was about."""
    await profile.reviewed()
    # Still bookable through another offering: a mentor with none left is
    # hidden altogether (#15), which is not what this test is about.
    await add_session_type(profile.engine, profile.mentor, name="Another offering")
    async with profile.engine.begin() as conn:
        await conn.execute(
            text("UPDATE session_types SET deleted_at = now() WHERE id = :t"),
            {"t": profile.offering},
        )

    (row,) = (await profile.listed())["data"]

    assert row["session_type"]["id"] == str(profile.offering)
