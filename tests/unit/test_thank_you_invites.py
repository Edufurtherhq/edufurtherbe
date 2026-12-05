"""Who is invited to thank whom, and the link they get (decision 372)."""

from __future__ import annotations

import datetime as dt
from uuid import UUID

import pytest

from app.domain.thank_you_videos import (
    TOKEN_HASH_BYTES,
    WAVE_MAX,
    PairStats,
    assign_mentors,
    campaign_tag,
    choose_invites,
    end_of_day,
    keep_top,
    mentor_tag,
    new_invite_token,
    send_tag,
    session_facts,
    token_digest,
    upload_link,
    wave_name,
    window_start,
)

NOW = dt.datetime(2026, 12, 2, 12, tzinfo=dt.UTC)


def uid(n: int) -> UUID:
    return UUID(int=n)


def pair(
    mentor: int,
    mentee: int,
    *,
    window: int = 1,
    total: int | None = None,
    reviewed: bool = False,
    days_ago: int = 10,
) -> PairStats:
    return PairStats(
        mentor_id=uid(mentor),
        mentee_id=uid(mentee),
        sessions_in_window=window,
        sessions_all_time=window if total is None else total,
        minutes_all_time=45 * (window if total is None else total),
        reviewed=reviewed,
        last_session_at=NOW - dt.timedelta(days=days_ago),
    )


def chosen(pairs: list[PairStats], top: int = 5) -> set[tuple[int, int]]:
    return {(p.mentor_id.int, p.mentee_id.int) for p in choose_invites(pairs, top=top)}


def chosen_with(
    pairs: list[PairStats], invited: dict[UUID, UUID], top: int
) -> set[tuple[int, int]]:
    return {
        (p.mentor_id.int, p.mentee_id.int) for p in choose_invites(pairs, top=top, invited=invited)
    }


class TestAssignment:
    def test_nothing_in_nothing_out(self) -> None:
        assert choose_invites([]) == []

    def test_a_single_pair_is_invited(self) -> None:
        assert chosen([pair(1, 100)]) == {(1, 100)}

    def test_only_a_pair_with_a_session_in_the_window_is_a_candidate(self) -> None:
        # Mentor 1 has more sessions all time, none of them in the window.
        assert chosen([pair(1, 100, window=0, total=9), pair(2, 100, window=1)]) == {(2, 100)}
        assert chosen([pair(1, 100, window=0, total=9)]) == set()

    def test_most_sessions_in_the_window_wins(self) -> None:
        pairs = [pair(1, 100, window=2, total=2), pair(2, 100, window=3, total=3)]
        assert chosen(pairs) == {(2, 100)}
        assert chosen(list(reversed(pairs))) == {(2, 100)}

    def test_the_window_outranks_all_time_and_review_and_recency(self) -> None:
        pairs = [
            pair(1, 100, window=2, total=2, days_ago=50),
            pair(2, 100, window=1, total=9, reviewed=True, days_ago=1),
        ]
        assert chosen(pairs) == {(1, 100)}

    def test_then_most_sessions_all_time(self) -> None:
        pairs = [
            pair(1, 100, window=2, total=5, days_ago=50),
            pair(2, 100, window=2, total=4, reviewed=True, days_ago=1),
        ]
        assert chosen(pairs) == {(1, 100)}
        assert chosen(list(reversed(pairs))) == {(1, 100)}

    def test_then_the_mentor_they_reviewed(self) -> None:
        pairs = [
            pair(1, 100, window=2, total=4, days_ago=1),
            pair(2, 100, window=2, total=4, reviewed=True, days_ago=50),
        ]
        assert chosen(pairs) == {(2, 100)}
        assert chosen(list(reversed(pairs))) == {(2, 100)}

    def test_then_the_most_recent_session(self) -> None:
        pairs = [
            pair(1, 100, window=2, total=4, reviewed=True, days_ago=30),
            pair(2, 100, window=2, total=4, reviewed=True, days_ago=3),
        ]
        assert chosen(pairs) == {(2, 100)}
        assert chosen(list(reversed(pairs))) == {(2, 100)}

    def test_a_full_tie_is_settled_the_same_way_every_run(self) -> None:
        pairs = [pair(2, 100), pair(1, 100)]
        assert chosen(pairs) == chosen(list(reversed(pairs))) == {(1, 100)}

    def test_each_mentee_is_invited_once(self) -> None:
        pairs = [pair(m, 100 + e, window=1 + (m + e) % 3) for m in (1, 2, 3) for e in range(6)]
        mentees = [p.mentee_id for p in choose_invites(pairs, top=10)]
        assert len(mentees) == len(set(mentees)) == 6


class TestTopPerMentor:
    def test_a_mentor_keeps_their_top_n_by_sessions_in_the_window(self) -> None:
        pairs = [pair(1, 100 + n, window=n, total=n) for n in range(1, 8)]
        assert chosen(pairs, top=3) == {(1, 107), (1, 106), (1, 105)}

    def test_then_by_the_most_recent_session(self) -> None:
        pairs = [
            pair(1, 100, window=2, days_ago=40),
            pair(1, 101, window=2, days_ago=4),
            pair(1, 102, window=2, days_ago=20),
        ]
        assert chosen(pairs, top=2) == {(1, 101), (1, 102)}

    def test_the_cut_is_per_mentor(self) -> None:
        pairs = [pair(1, 100 + n) for n in range(3)] + [pair(2, 200 + n) for n in range(3)]
        result = chosen(pairs, top=2)
        assert len(result) == 4
        assert {m for m, _ in result} == {1, 2}

    def test_the_cut_comes_after_the_assignment(self) -> None:
        """A mentee assigned elsewhere does not take one of a mentor's places."""
        pairs = [
            pair(1, 100, window=5),
            pair(2, 100, window=9),
            pair(1, 101, window=1),
        ]
        assert chosen(pairs, top=1) == {(2, 100), (1, 101)}

    def test_the_result_is_grouped_by_mentor_in_rank_order(self) -> None:
        pairs = [pair(2, 200, window=1), pair(1, 100, window=1), pair(1, 101, window=3)]
        assert [(p.mentor_id.int, p.mentee_id.int) for p in choose_invites(pairs)] == [
            (1, 101),
            (1, 100),
            (2, 200),
        ]

    def test_choosing_is_assigning_then_the_cut(self) -> None:
        pairs = [pair(1, 100 + n, window=1 + n) for n in range(4)] + [pair(2, 100, window=9)]
        assigned = assign_mentors(pairs)
        assert len(assigned) == 4
        assert keep_top(assigned, top=2) == choose_invites(pairs, top=2)

    def test_mentees_already_invited_take_their_mentors_slots(self) -> None:
        """Across runs a mentor never holds more than ``top`` invites."""
        pairs = [pair(1, 100 + n, window=1 + n) for n in range(4)]
        invited = {uid(900): uid(1), uid(901): uid(1)}
        assert chosen_with(pairs, invited, top=3) == {(1, 103)}
        assert chosen_with(pairs, {uid(900 + n): uid(1) for n in range(3)}, top=3) == set()

    def test_an_invited_mentee_stays_with_the_mentor_they_were_invited_for(self) -> None:
        """Mentor 2 now outranks mentor 1 for mentee 100, who was invited to
        thank mentor 1: no second invite, and mentor 2's slot stays free."""
        pairs = [pair(1, 100, window=1), pair(2, 100, window=9), pair(2, 101, window=1)]
        assert chosen_with(pairs, {uid(100): uid(1)}, top=1) == {(2, 101)}

    def test_another_mentors_invites_take_none_of_these_slots(self) -> None:
        pairs = [pair(1, 100), pair(1, 101)]
        assert chosen_with(pairs, {uid(900): uid(2)}, top=2) == {(1, 100), (1, 101)}

    def test_top_is_at_least_one(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            choose_invites([pair(1, 100)], top=0)


class TestWindow:
    def test_months_back_on_the_calendar(self) -> None:
        assert window_start(NOW, 18) == dt.datetime(2025, 6, 2, 12, tzinfo=dt.UTC)
        assert window_start(NOW, 12) == dt.datetime(2025, 12, 2, 12, tzinfo=dt.UTC)

    def test_the_day_is_clamped_to_a_short_month(self) -> None:
        end_of_august = dt.datetime(2026, 8, 31, tzinfo=dt.UTC)
        assert window_start(end_of_august, 6) == dt.datetime(2026, 2, 28, tzinfo=dt.UTC)

    def test_across_a_year_boundary(self) -> None:
        january = dt.datetime(2026, 1, 15, tzinfo=dt.UTC)
        assert window_start(january, 1) == dt.datetime(2025, 12, 15, tzinfo=dt.UTC)

    def test_refuses_a_naive_now_or_no_months(self) -> None:
        with pytest.raises(ValueError, match="timezone"):
            window_start(dt.datetime(2026, 1, 1), 3)
        with pytest.raises(ValueError, match="one month"):
            window_start(NOW, 0)


class TestLink:
    def test_the_token_is_stored_only_as_its_sha256(self) -> None:
        token, digest = new_invite_token()
        assert len(digest) == TOKEN_HASH_BYTES
        assert digest == token_digest(token)
        assert token.encode() not in digest
        assert len(token) >= 43

    def test_every_token_is_new(self) -> None:
        assert new_invite_token()[0] != new_invite_token()[0]

    def test_the_upload_link(self) -> None:
        assert upload_link("https://app.example.test/", "abc_-1") == (
            "https://app.example.test/thank-you/abc_-1"
        )

    def test_no_link_without_an_origin(self) -> None:
        with pytest.raises(ValueError, match="origin"):
            upload_link("", "abc")

    def test_an_expiry_day_runs_to_its_end_in_utc(self) -> None:
        assert end_of_day(dt.date(2027, 1, 31)) == dt.datetime(2027, 2, 1, tzinfo=dt.UTC)


class TestTags:
    def test_the_mentor_tag_is_their_handle(self) -> None:
        assert mentor_tag("ada-obi", uid(1)) == "ty-mentor-ada-obi"

    def test_without_a_handle_it_is_their_id(self) -> None:
        assert mentor_tag(None, uid(1)) == f"ty-mentor-{uid(1)}"

    def test_the_campaign_tag(self) -> None:
        assert campaign_tag("thank-you-2026") == "ty-thank-you-2026"

    def test_the_send_tag_is_its_own(self) -> None:
        assert send_tag("thank-you-2026") == "ty-send-thank-you-2026"
        assert send_tag("thank-you-2026") != campaign_tag("thank-you-2026")

    def test_a_wave_has_its_own_send_tag(self) -> None:
        """A later wave starts a different automation: only the trigger differs."""
        assert send_tag("thank-you-2026", "2") == "ty-send-thank-you-2026-wave-2"
        assert send_tag("thank-you-2026", None) == "ty-send-thank-you-2026"

    @pytest.mark.parametrize("name", ["2", "dec", "jan2027", "a" * WAVE_MAX])
    def test_a_short_lowercase_wave_name_is_kept(self, name: str) -> None:
        assert wave_name(name) == name

    @pytest.mark.parametrize(
        "name", ["", "Wave2", "wave-2", "wave 2", "2_b", "a" * (WAVE_MAX + 1), "é", "2\n"]
    )
    def test_any_other_wave_name_is_refused(self, name: str) -> None:
        with pytest.raises(ValueError, match="wave"):
            wave_name(name)
        with pytest.raises(ValueError, match="wave"):
            send_tag("thank-you-2026", name)


class TestSessionFacts:
    """The contact's session fields: numbers, and the same ready to print,
    since Emailit's templates cannot choose a singular."""

    def test_one_session_is_singular(self) -> None:
        assert session_facts(1, 45) == {
            "session_count": "1",
            "session_minutes": "45",
            "sessions_text": "1 session",
            "minutes_text": "45 minutes",
        }

    def test_more_than_one_is_plural(self) -> None:
        assert session_facts(4, 180) == {
            "session_count": "4",
            "session_minutes": "180",
            "sessions_text": "4 sessions",
            "minutes_text": "180 minutes",
        }
