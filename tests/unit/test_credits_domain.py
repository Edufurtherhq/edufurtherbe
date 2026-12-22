"""The credit vocabularies and the two rules that decide when a lot dies.

**Every value here has a producer, and that is the assertion.** Settled decision
#21 struck `credit_source` by name — the canonical DDL declares seven sources
while payments are out of scope by decision #8, so `purchase` is a schema
asserting a choice nobody took. The test below fails when a member is added
without something in this phase that writes it.

The expiry rules are here rather than beside the grant call sites because there
are four of them — the starter, the unlock, the monthly job and the ETL — and a
predicate in four places is non-negotiable #8 rather than four call sites being
explicit.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.core.config import CREDIT_CEILING, Settings
from app.domain.credits import (
    HISTORICAL_SOURCES,
    INVITE_NEXT,
    LEVEL_SOURCES,
    NON_EXPIRING,
    SOURCE_BUCKET,
    CreditLadder,
    CreditReason,
    CreditSource,
    CreditState,
    LevelFacts,
    allowance_for,
    card_level,
    credit_ladder,
    end_of_month,
    expiry_for,
    invite_case,
    level_allowance,
    level_of,
    level_owed,
    lifted_by_attending,
    refund_expiry,
    state_for,
)

#: Built from explicit settings, so these assertions are about the code rather
#: than about the machine the suite runs on.
LADDER = credit_ladder(Settings(_env_file=None))


class TestVocabularies:
    """A member with no producer is the defect #21 exists to catch."""

    def test_every_source_shipped_has_a_producer_in_this_phase(self) -> None:
        assert {source.value for source in CreditSource} == {
            "profile_completed",
            "referral_unlock",
            "monthly_free",
            "refund",
            "opening_balance",
            # Deferred at PR 1 under #21 because nothing wrote one; ships with
            # the admin endpoint that does.
            "admin_grant",
            # Decision 308's mid-month top-up, written by `credit_grants`.
            "level_top_up",
        }

    def test_nothing_writes_a_historical_source(self) -> None:
        """**The member decision 308 retired stays only to be read.** Rows carry
        it and a `CHECK` cannot drop a value a row holds; a writer naming it
        again would bring back the one-off bonus level 2 replaced.

        Both spellings a writer could use are searched: the ORM's
        ``source=CreditSource.<member>`` and the ETL's raw SQL, which names the
        value as a quoted literal in an ``INSERT`` (the migration's starter did
        exactly that, so a search for the first alone would have missed it)."""
        src = Path(__file__).parents[2] / "src" / "app"
        for path in src.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for source in HISTORICAL_SOURCES:
                assert f"source=CreditSource.{source.name}" not in text, path
                if "INSERT INTO credit_lots" in text:
                    assert f"'{source.value}'" not in text, path

    def test_the_starter_still_has_its_migration_producer(self) -> None:
        """The accepting half: `profile_completed` is not historical, because
        the cutover still writes it."""
        assert CreditSource.PROFILE_COMPLETED not in HISTORICAL_SOURCES
        assert CreditSource.REFERRAL_UNLOCK in HISTORICAL_SOURCES

    def test_purchase_and_promotional_are_absent(self) -> None:
        """Payments are out of scope (#8) and nothing grants promotionally.

        Named rather than left to the set comparison above, because these two are
        exactly what the canonical DDL would have had us ship.
        """
        values = {source.value for source in CreditSource}
        assert "purchase" not in values
        assert "promotional" not in values

    def test_admin_grant_shipped_only_once_it_had_a_writer(self) -> None:
        """**#21 working, not being overridden.** The member was deferred at PR 1
        on the argument that nothing wrote one; it arrives in the same change as
        the endpoint that does.

        Asserted alongside the two that are still absent, so the file records the
        difference between "deferred" and "never" rather than leaving a reader to
        infer it from an omission.
        """
        assert "admin_grant" in {source.value for source in CreditSource}

    def test_every_reason_shipped_has_a_producer_in_this_phase(self) -> None:
        assert {reason.value for reason in CreditReason} == {
            "grant",
            "session_booked",
            "session_cancelled_refund",
            "session_no_show_refund",
            # Three producers, one member: `transition()` on decline and on
            # withdraw, and `expire_requests()` on the sweep. They share a
            # member because they share a *policy* — a request that never
            # became a session always returns the credit — while the two above
            # are separate precisely because theirs differ.
            "request_unfulfilled",
            "lot_expired",
        }

    def test_no_show_forfeit_is_absent(self) -> None:
        """A mentee who does not turn up writes no row.

        The canonical DDL carries `session_no_show_forfeit`, which reads as a
        transaction and is not one: the credit left the balance when the session
        was booked, and not refunding it is the *absence* of a row rather than a
        negative one. A member for it would invite a double debit.
        """
        assert "session_no_show_forfeit" not in {reason.value for reason in CreditReason}


class TestQuantities:
    def test_the_level_ladder(self) -> None:
        """What each level's month pays (decision 308), asserted independently:
        nothing holds them in a fixed relation beyond never decreasing."""
        ladder = LADDER
        assert ladder.starter == 1
        assert ladder.invited == 2
        assert ladder.monthly == 3


@pytest.mark.parametrize(
    ("onboarded", "invited", "attended", "unlocked", "lifted"),
    [
        # The rule change's own: attended, onboarded, not already at 3.
        (True, False, True, False, True),
        (True, True, True, False, True),
        # Already unlocked (grandfathered or not): level 3 before and after.
        (True, False, True, True, False),
        (False, False, True, True, False),
        (False, False, False, True, False),
        # Not attended, or not onboarded: the rule changed nothing for them.
        (True, False, False, False, False),
        (True, True, False, False, False),
        (False, False, True, False, False),
    ],
)
def test_who_the_rule_change_lifted(
    *, onboarded: bool, invited: bool, attended: bool, unlocked: bool, lifted: bool
) -> None:
    """The one-off top-up's scope (decision 370, owner 2026-11-25)."""
    facts = LevelFacts(onboarded=onboarded, invited=invited, unlocked=unlocked, attended=attended)
    assert lifted_by_attending(facts) is lifted


class TestInviteCase:
    """Decision 371: a credits email asks for an invite only while one would
    still lift the mentee."""

    @pytest.mark.parametrize(
        ("onboarded", "invited", "attended", "unlocked", "case"),
        [
            # Onboarded, nothing else, or attended too: an invite would lift them.
            (True, False, False, False, INVITE_NEXT),
            (True, False, True, False, INVITE_NEXT),
            # Invited already, or unlocked: nothing left to invite for.
            (True, True, False, False, ""),
            (True, True, True, False, ""),
            (True, False, False, True, ""),
            (False, False, False, True, ""),
            # Not onboarded: no credits email is owed the invite wording.
            (False, False, False, False, ""),
            (False, False, True, False, ""),
        ],
    )
    def test_the_case_follows_the_facts(
        self, *, onboarded: bool, invited: bool, attended: bool, unlocked: bool, case: str
    ) -> None:
        facts = LevelFacts(
            onboarded=onboarded, invited=invited, unlocked=unlocked, attended=attended
        )
        assert invite_case(facts) == case


class TestLevels:
    """Decision 308: a mentee's month pays their level, and the facts decide it."""

    @pytest.mark.parametrize(
        ("onboarded", "invited", "attended", "unlocked", "level"),
        [
            (False, False, False, False, 0),
            (True, False, False, False, 1),
            # Decision 370: either an invite or a completed session is level 2.
            (True, True, False, False, 2),
            (True, False, True, False, 2),
            # Both are level 3, before or after the unlock row is written.
            (True, True, True, False, 3),
            (True, True, True, True, 3),
            # Neither counts before the mentee has onboarded.
            (False, True, False, False, 0),
            (False, False, True, False, 0),
            (False, True, True, False, 0),
            # The unlock alone is level 3: ~1,200 grandfathered migrated mentees
            # hold one with no invite and no onboarding row the API wrote.
            (False, False, False, True, 3),
            (True, False, False, True, 3),
            (False, True, False, True, 3),
            (False, False, True, True, 3),
            (True, True, False, True, 3),
            (True, False, True, True, 3),
            (False, True, True, True, 3),
        ],
    )
    def test_every_combination_of_facts(
        self, *, onboarded: bool, invited: bool, attended: bool, unlocked: bool, level: int
    ) -> None:
        """All sixteen combinations, because a predicate written with `or`
        where it meant `and` passes the happy rows."""
        facts = LevelFacts(
            onboarded=onboarded,
            invited=invited,
            unlocked=unlocked,
            attended=attended,
        )
        assert level_allowance(facts, LADDER) == level

    @pytest.mark.parametrize(
        ("facts", "number"),
        [
            (
                LevelFacts(onboarded=False, invited=False, unlocked=False, attended=False),
                0,
            ),
            (LevelFacts(onboarded=True, invited=False, unlocked=False, attended=False), 1),
            (LevelFacts(onboarded=True, invited=True, unlocked=False, attended=False), 2),
            (LevelFacts(onboarded=True, invited=False, unlocked=False, attended=True), 2),
            (LevelFacts(onboarded=True, invited=True, unlocked=True, attended=True), 3),
            (LevelFacts(onboarded=False, invited=True, unlocked=False, attended=False), 0),
            (LevelFacts(onboarded=False, invited=False, unlocked=True, attended=False), 3),
        ],
    )
    def test_the_level_number_is_the_rung_not_the_amount(
        self, facts: LevelFacts, number: int
    ) -> None:
        """**Found by GitHub review on #576.** The level is 0 to 3 whatever the
        ladder pays: on a ladder of 2/4/7 credits an unlocked mentee is level 3
        and paid 7, never "level 7"."""
        ladder = CreditLadder(starter=2, invited=4, monthly=7)
        assert level_of(facts) == number
        assert level_allowance(facts, ladder) == (0, 2, 4, 7)[number]

    def test_the_levels_follow_the_ladder_not_literals(self) -> None:
        ladder = CreditLadder(starter=2, invited=4, monthly=7)
        assert level_allowance(LevelFacts(True, False, False, False), ladder) == 2
        assert level_allowance(LevelFacts(True, True, False, False), ladder) == 4
        assert level_allowance(LevelFacts(True, False, False, True), ladder) == 4
        assert level_allowance(LevelFacts(True, True, True, True), ladder) == 7

    @pytest.mark.parametrize(("level", "drawn"), [(0, 1), (1, 1), (2, 2), (3, 3)])
    def test_the_card_never_draws_below_level_one(self, level: int, drawn: int) -> None:
        """A level-0 card at 0 would publish a zero denominator."""
        assert card_level(level, LADDER) == drawn

    @pytest.mark.parametrize(
        ("level", "granted", "owed"),
        [
            (3, 0, 3),  # the 1st
            (3, 3, 0),  # a re-run, spent or not
            (2, 1, 1),  # a rise from 1 to 2 pays the difference, not a refill
            (3, 2, 1),
            (1, 3, 0),  # never negative: the deploy month's older lots
            (0, 0, 0),
        ],
    )
    def test_what_a_period_still_owes(self, level: int, granted: int, owed: int) -> None:
        assert level_owed(level, granted) == owed


class TestTheLevelSources:
    def test_the_level_counts_exactly_the_monthly_bucket(self) -> None:
        """Derived, so the bar and the count cannot disagree about a source."""
        assert {s for s, bucket in SOURCE_BUCKET.items() if bucket == "monthly"} == LEVEL_SOURCES

    def test_a_refund_and_an_admin_grant_are_outside_the_level(self) -> None:
        """Both may lift a balance above the level until the reset (owner,
        2026-11-05); counting either would shrink the next top-up."""
        assert CreditSource.REFUND not in LEVEL_SOURCES
        assert CreditSource.ADMIN_GRANT not in LEVEL_SOURCES

    def test_the_starter_and_the_old_bonus_still_count(self) -> None:
        """A starter or invite lot is a level credit, so a top-up in its month
        does not pay that level a second time."""
        assert HISTORICAL_SOURCES <= LEVEL_SOURCES
        assert {
            CreditSource.MONTHLY_FREE,
            CreditSource.LEVEL_TOP_UP,
            CreditSource.PROFILE_COMPLETED,
            CreditSource.OPENING_BALANCE,
        } <= LEVEL_SOURCES


class TestEndOfMonth:
    @pytest.mark.parametrize(
        ("moment", "expected"),
        [
            (datetime(2026, 9, 1, 0, 0, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)),
            (datetime(2026, 9, 30, 23, 59, tzinfo=UTC), datetime(2026, 10, 1, tzinfo=UTC)),
            (datetime(2026, 12, 15, 12, 0, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)),
            # February, and a leap year, because the naive `day + 31` is wrong twice.
            (datetime(2028, 2, 3, 9, 0, tzinfo=UTC), datetime(2028, 3, 1, tzinfo=UTC)),
        ],
    )
    def test_it_is_the_first_of_the_next_month(self, moment: datetime, expected: datetime) -> None:
        """**Exclusive, and that is the card's promise.**

        The dashboard renders `Next reset date: 1st, Sep 2026`, so a lot granted
        in August must still be spendable on 31 August and dead on 1 September.
        An inclusive end-of-August would kill it a day early, which the card
        would then contradict on screen.
        """
        assert end_of_month(moment) == expected

    def test_it_rolls_the_year(self) -> None:
        assert end_of_month(datetime(2026, 12, 31, 23, 0, tzinfo=UTC)).year == 2027


class TestExpiryFor:
    def test_nothing_outlives_the_reset_any_more(self) -> None:
        """Decision 308: every credit dies at the month end, the starter
        included. The set stays for purchased lots, which must never expire."""
        assert frozenset() == NON_EXPIRING

    @pytest.mark.parametrize(
        "source",
        [
            CreditSource.PROFILE_COMPLETED,
            CreditSource.ADMIN_GRANT,
            CreditSource.REFERRAL_UNLOCK,
            CreditSource.MONTHLY_FREE,
            CreditSource.OPENING_BALANCE,
            CreditSource.LEVEL_TOP_UP,
        ],
    )
    def test_every_other_grant_dies_at_the_reset(self, source: CreditSource) -> None:
        now = datetime(2026, 8, 20, 10, 0, tzinfo=UTC)
        assert expiry_for(source, now=now) == datetime(2026, 9, 1, tzinfo=UTC)

    def test_refund_is_not_answerable_here(self) -> None:
        """A refund inherits from the lot it replaces, so it needs that lot.

        Routing it through this function would mean guessing, and the guess that
        looks harmless — end of month — is the one that turns a purchased credit
        perishable.
        """
        with pytest.raises(ValueError, match="refund"):
            expiry_for(CreditSource.REFUND, now=datetime(2026, 8, 20, tzinfo=UTC))


class TestRefundExpiry:
    def test_a_refund_of_a_perishable_credit_dies_at_the_next_reset(self) -> None:
        """Not the original date — the original may already have passed.

        Both refund triggers are settled *after* the session, so a mentor
        no-show on 2 September refunds a credit spent in August. Returning the
        original date would hand back something already dead.
        """
        original = datetime(2026, 8, 31, 23, 0, tzinfo=UTC)
        assert refund_expiry(original, now=datetime(2026, 9, 2, tzinfo=UTC)) == datetime(
            2026, 10, 1, tzinfo=UTC
        )

    def test_a_refund_of_a_never_expiring_credit_never_expires(self) -> None:
        """Every purchased credit, once payments land (no source is
        non-expiring since decision 308, but the rule is kept for them).

        D7 is blunt about the second: expiring something somebody bought is a
        chargeback and, in several jurisdictions, unlawful. Inheriting the
        *semantics* rather than the date is what makes that safe before the
        payments work exists to test it.
        """
        assert refund_expiry(None, now=datetime(2026, 9, 2, tzinfo=UTC)) is None


class TestEndOfMonthNormalises:
    """**The reset is a platform boundary, so the caller's zone must not decide
    it.** The implementation read `moment.year`/`moment.month` from whatever
    tzinfo it was handed, while the module docstring promised UTC."""

    def test_a_lagos_instant_in_the_last_hour_of_the_month(self) -> None:
        """`2026-09-01T00:30+01:00` is `2026-08-31T23:30Z` — still August.

        Unnormalised this returned October: a whole extra month of credit for
        anyone east of UTC granted in the final hour.
        """
        from zoneinfo import ZoneInfo

        lagos = datetime(2026, 9, 1, 0, 30, tzinfo=ZoneInfo("Africa/Lagos"))

        assert end_of_month(lagos) == datetime(2026, 9, 1, tzinfo=UTC)

    def test_a_toronto_instant_in_the_first_hours_of_the_month(self) -> None:
        """The mirror case, west of UTC: `2026-08-31T21:00-04:00` is already
        `2026-09-01T01:00Z`, so the lot belongs to September's reset."""
        from zoneinfo import ZoneInfo

        toronto = datetime(2026, 8, 31, 21, 0, tzinfo=ZoneInfo("America/Toronto"))

        assert end_of_month(toronto) == datetime(2026, 10, 1, tzinfo=UTC)

    def test_a_naive_datetime_is_refused(self) -> None:
        """Assuming UTC is how an offset gets silently discarded — the same
        reason every timestamp column here is `timestamptz`."""
        with pytest.raises(ValueError, match="aware"):
            end_of_month(datetime(2026, 8, 15, 12, 0))


@pytest.mark.usefixtures("fresh_settings")
class TestTheLadderIsConfigured:
    """The sizes come from settings; the rules do not.

    **What is configurable and what is not is the point of this class.** How much
    a starter is worth can move; that it never expires cannot, because
    `NON_EXPIRING` is a statement about what the credit is *for* rather than
    about its size.

    Every test here builds `Settings` directly. `credit_ladder` takes the object
    precisely so this is possible — an earlier version called `get_settings()`
    itself, and these tests had to monkeypatch the environment and clear an
    `lru_cache` to say anything at all. `_env_file=None` isolates them from the
    dotenv file, which is the same isolation the test app uses; environment
    variables are still read, so the `CREDIT_*` aliases are genuinely exercised.
    """

    def test_the_defaults_are_what_shipped(self) -> None:
        """An unset environment behaves exactly as before this became
        configuration — which is what makes it safe to deploy ahead of deciding
        any new numbers.

        **The keys are unset rather than merely unmentioned**, by the shared
        `fresh_settings` the class uses. An earlier version
        asserted this while reading the ambient environment and the dotenv file,
        so it was a statement about the machine: green on CI, red on a developer
        box holding `CREDIT_MONTHLY_ALLOWANCE=5`, and never once exercising the
        defaults it names.
        """
        ladder = credit_ladder(Settings(_env_file=None))

        assert (ladder.starter, ladder.invited, ladder.monthly) == (1, 2, 3)

    def test_an_override_moves_the_grant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The whole reason for the change, and it exercises the `CREDIT_*`
        aliases rather than the field names."""
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", "5")
        monkeypatch.setenv("CREDIT_STARTER_GRANT", "2")

        ladder = credit_ladder(Settings(_env_file=None))

        assert (ladder.starter, ladder.monthly) == (2, 5)

    def test_the_bands_follow_the_level(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """**The relationship, not the number**, and both derived values together:
        the card's allowance and state describe one balance against one level."""
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", "5")
        ladder = credit_ladder(Settings(_env_file=None))
        level = level_allowance(LevelFacts(True, True, True, True), ladder)

        assert level == 5
        assert allowance_for(4, level) == 5
        assert state_for(4, level) is CreditState.MODERATE
        assert state_for(5, level) is CreditState.ON_TRACK

    def test_zero_and_one_stay_absolute(self) -> None:
        """They are not proportions. *Nothing left* and *one left* mean the same
        thing whatever the level is — so a level-1 mentee holding their one
        credit reads `low`."""
        assert state_for(0, 10) is CreditState.EXHAUSTED
        assert state_for(1, 10) is CreditState.LOW
        assert state_for(1, 1) is CreditState.LOW

    def test_levels_that_decrease_are_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A higher level paying less would make inviting a friend cost credits."""
        monkeypatch.setenv("CREDIT_REFERRAL_UNLOCK_GRANT", "4")
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", "3")

        with pytest.raises(ValidationError, match="credit levels must not decrease"):
            Settings(_env_file=None)

    def test_equal_levels_are_allowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The accepting edge: `<=`, not `<`."""
        for key in (
            "CREDIT_STARTER_GRANT",
            "CREDIT_REFERRAL_UNLOCK_GRANT",
            "CREDIT_MONTHLY_ALLOWANCE",
        ):
            monkeypatch.setenv(key, "3")

        assert credit_ladder(Settings(_env_file=None)) == CreditLadder(3, 3, 3)

    def test_a_grant_of_zero_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """`ck_credit_lots_quantity_granted_positive` would refuse the lot at the
        database; refusing it here names the setting instead of the constraint,
        and fails before anybody is granted nothing.

        **`match=` is the point.** Without it any Settings validator satisfies
        this — including the two unrelated ones that fire on a stale
        `EDUFURTHER_*` variable or mismatched Supabase credentials — so the test
        would pass with `gt=0` deleted from all three fields.

        Matched on the **alias**, `CREDIT_STARTER_GRANT`, because that is the
        name pydantic puts in the message and the one an operator actually sets.
        """
        monkeypatch.setenv("CREDIT_STARTER_GRANT", "0")

        with pytest.raises(ValidationError, match="CREDIT_STARTER_GRANT"):
            Settings(_env_file=None)

    def test_a_value_the_column_cannot_hold_is_refused_at_startup(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """**The bound the `gt=0` had no partner for.**

        These settings flow into `credit_lots.quantity_granted`, a `smallint`.
        Unbounded, `CREDIT_MONTHLY_ALLOWANCE=40000` passed startup and then every
        monthly grant failed at *insert* — a configuration mistake surfacing on
        the 1st, inside a scheduled job nobody watches, as a database range error
        rather than at boot where it belongs.

        The same value caps what an admin may hand out in one action, so
        unbounded here was unbounded authority too.
        """
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", "40000")

        with pytest.raises(ValidationError, match="CREDIT_MONTHLY_ALLOWANCE"):
            Settings(_env_file=None)

    def test_the_ceiling_itself_is_allowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The accepting edge, asserted as a pair with the one above because an
        off-by-one here is invisible: written `lt` rather than `le`, the
        rejecting test still passes and a legitimate value at the ceiling is
        refused."""
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", str(CREDIT_CEILING))

        assert Settings(_env_file=None).credit_monthly_allowance == CREDIT_CEILING

    def test_every_rung_is_bounded_not_just_the_monthly_one(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All three reach the same `smallint`. Bounding one and not the others
        would leave the hole open on the two nobody thought about."""
        for key in (
            "CREDIT_STARTER_GRANT",
            "CREDIT_REFERRAL_UNLOCK_GRANT",
            "CREDIT_MONTHLY_ALLOWANCE",
        ):
            monkeypatch.setenv(key, str(CREDIT_CEILING + 1))
            with pytest.raises(ValidationError, match=key):
                Settings(_env_file=None)
            monkeypatch.delenv(key)

    def test_a_negative_grant_is_refused(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A debit wearing a grant's name."""
        monkeypatch.setenv("CREDIT_MONTHLY_ALLOWANCE", "-3")

        with pytest.raises(ValidationError, match="CREDIT_MONTHLY_ALLOWANCE"):
            Settings(_env_file=None)
