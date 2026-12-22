"""Turning a session into the strings a template asked for.

**The failure this prevents is a delivered email, not a crash.** Loops accepts a
missing merge field and renders it as nothing, so an unresolved name arrives as
*"Hi , your session on "* — no error, no failed row, no way to notice. Every
refusal asserted here is a refusal chosen over that.

**The recipient is the unit, not the message.** A mentor in Lagos and a mentee in
Toronto are told the same instant in two different local times, and getting that
wrong produces a plausible email that sends somebody to the wrong hour.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import replace

import pytest
from tests.unit.helpers.template_registry import live_variables

from app.domain.enums import SessionReasonCode
from app.domain.messages import (
    ALIASES,
    NO_REASON_TITLE,
    REASON_TITLES,
    RESOLVERS,
    SESSION_TOPIC_FALLBACK,
    VENUE_FALLBACK,
    MessageContext,
    UnresolvedVariableError,
    build_variables,
    clip_length,
    clock,
)
from app.domain.notifications import AUDIENCE, Notification
from app.infra.db.outbox import VENUE_LABELS

LAGOS = "Africa/Lagos"  # UTC+1, no DST ever.
TORONTO = "America/Toronto"


def context(**overrides: object) -> MessageContext:
    base: dict[str, object] = {
        "recipient_name": "Ada Mentor",
        "recipient_timezone": LAGOS,
        "mentor_name": "Ada Mentor",
        "mentee_name": "Bo Mentee",
        "starts_at": dt.datetime(2026, 9, 1, 8, 0, tzinfo=dt.UTC),
        "topic": "Personal statements",
        "detail": "I want help with my SOP",
        "venue": "Google Meet",
        "session_id": "01a0-session",
        "app_base_url": "https://app.edufurther.org",
    }
    return MessageContext(**(base | overrides))  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# The registry holds together
# --------------------------------------------------------------------------


def test_every_alias_points_at_a_real_resolver() -> None:
    """**A dangling alias is a template that fails for no visible reason.**

    Found this way, twice. `feedbacklink` aliased to `feedbackUrl` before any
    resolver existed; it read as supported and would have failed naming a
    variable nobody had heard of. The alias came back with the resolver and left
    again with it when the message was withdrawn — which is the second time this
    test earned itself, and the reason it is not a comment.
    """
    dangling = {name: target for name, target in ALIASES.items() if target not in RESOLVERS}

    assert dangling == {}


def test_no_alias_shadows_a_canonical_name() -> None:
    """An alias that is also a resolver name would make lookup order matter."""
    assert set(ALIASES) & set(RESOLVERS) == set()


# --------------------------------------------------------------------------
# Rendering per recipient
# --------------------------------------------------------------------------


def test_the_time_is_rendered_in_the_recipients_zone() -> None:
    """08:00Z is 09:00 in Lagos and 04:00 in Toronto — one instant, two emails."""
    lagos = build_variables(["sessionTime", "sessionTimezone"], context())
    toronto = build_variables(
        ["sessionTime", "sessionTimezone"], context(recipient_timezone=TORONTO)
    )

    assert lagos["sessionTime"] == "9:00 AM"
    assert toronto["sessionTime"] == "4:00 AM"
    # The zone reads as its code at the session's moment: summer time in September.
    assert (lagos["sessionTimezone"], toronto["sessionTimezone"]) == ("WAT", "EDT")


def test_a_suggested_time_names_its_own_zone_across_a_clock_change() -> None:
    """Toronto leaves summer time on 1 November 2026: a session in October and a
    time suggested for mid-November read in different zones, so each says its own."""
    across = context(
        recipient_timezone=TORONTO,
        starts_at=dt.datetime(2026, 10, 20, 15, tzinfo=dt.UTC),
        extras={"suggested_starts_at": "2026-11-17T15:00:00+00:00"},
    )
    names = ["sessionTimezone", "suggestedTimezone", "suggestedTime"]
    filled = build_variables(names, across)
    assert (filled["sessionTimezone"], filled["suggestedTimezone"]) == ("EDT", "EST")
    assert filled["suggestedTime"] == "10:00 AM"


def test_a_zone_with_no_common_code_reads_as_its_offset() -> None:
    filled = build_variables(["sessionTimezone"], context(recipient_timezone="Asia/Dubai"))
    assert filled["sessionTimezone"] == "+04"


def test_a_date_can_differ_between_the_two_parties() -> None:
    """**The reason the zone travels with the time.** 00:30Z on the 2nd is still
    the 1st in Toronto, so the two parties are told different dates for one
    session — correctly, and unreadably without `sessionTimezone`."""
    at_midnight = context(starts_at=dt.datetime(2026, 9, 2, 0, 30, tzinfo=dt.UTC))

    lagos = build_variables(["sessionDate"], at_midnight)
    toronto = build_variables(
        ["sessionDate"], context(starts_at=at_midnight.starts_at, recipient_timezone=TORONTO)
    )

    assert "02 Sep" in lagos["sessionDate"]
    assert "01 Sep" in toronto["sessionDate"]


def test_the_other_party_is_whoever_the_recipient_is_not() -> None:
    """`attendee` is the one recipient-relative name the old templates use."""
    to_mentor = build_variables(["attendee"], context(recipient_role="mentor"))
    to_mentee = build_variables(
        ["attendee"], context(recipient_name="Bo Mentee", recipient_role="mentee")
    )

    assert to_mentor["attendee"] == "Bo Mentee"
    assert to_mentee["attendee"] == "Ada Mentor"


def test_the_other_party_is_chosen_by_the_recipients_side_not_their_name() -> None:
    """A name says nothing about a side: a mentee may share the mentor's name,
    and a mentor's name may read differently from the one on the session. The
    recipient's side decides, and anyone not the mentor is told the mentor."""
    to_mentee = context(
        recipient_name="Sam Obi",
        mentor_name="Sam Obi",
        mentee_name="Sam B",
        recipient_role="mentee",
    )
    to_mentor = context(
        recipient_name="Sam B", mentor_name="Sam Obi", mentee_name="Sam B", recipient_role="mentor"
    )
    to_neither = context(recipient_name="Sam Obi", recipient_role="")

    assert build_variables(["attendee"], to_mentee)["attendee"] == "Sam Obi"
    assert build_variables(["attendee"], to_mentor)["attendee"] == "Sam B"
    assert build_variables(["attendee"], to_neither)["attendee"] == "Ada Mentor"


# --------------------------------------------------------------------------
# The old template names work untouched
# --------------------------------------------------------------------------


def test_a_session_confirmation_resolves_without_editing_loops() -> None:
    """The exact field list of the live Session Confirmation template.

    **This is what makes the rename optional.** Aliases carry the older
    generation onto the same resolvers, so nothing has to be edited in Loops
    before the first send.
    """
    declared = [
        "name",
        "sessiondate",
        "sessiontime",
        "attendee",
        "location",
        "topic",
        "topicDiscuss",
        "sessionlink",
    ]

    built = build_variables(declared, context())

    assert set(built) == set(declared), "a template gets back exactly what it asked for"
    assert built["name"] == "Ada Mentor"
    assert built["topicDiscuss"] == "I want help with my SOP"
    assert built["sessionlink"] == "https://app.edufurther.org/sessions/01a0-session"


def test_a_session_request_resolves_the_newer_names() -> None:
    """The newer generation, which needs no aliases at all."""
    built = build_variables(
        ["mentorName", "menteeName", "sessionDate", "sessionTopic", "discuss", "webUrl"],
        context(),
    )

    assert built["mentorName"] == "Ada Mentor"
    assert built["menteeName"] == "Bo Mentee"
    assert built["webUrl"].endswith("/sessions/01a0-session")


# --------------------------------------------------------------------------
# `sessionUrl` is the session page
# --------------------------------------------------------------------------


def test_the_link_is_the_session_page_and_carries_no_meeting_url() -> None:
    """**The decision most likely to be "fixed" wrongly later.**

    Meeting links are withheld until the join window opens five minutes before
    the start, so that nobody joins early and a Join press is something the
    platform can record. A meeting URL here would hand the room out days ahead.
    """
    built = build_variables(["sessionUrl", "location"], context(venue="EduFurther video"))

    assert built["sessionUrl"] == "https://app.edufurther.org/sessions/01a0-session"
    # The venue is a label, never a URL.
    assert built["location"] == "EduFurther video"
    assert "daily.co" not in built["sessionUrl"]


# --------------------------------------------------------------------------
# Refusals — each one chosen over a blank field
# --------------------------------------------------------------------------


def test_a_name_nothing_can_produce_is_refused_by_name() -> None:
    with pytest.raises(UnresolvedVariableError, match="mentorRating"):
        build_variables(["mentorRating"], context())


def test_an_empty_declaration_is_refused_as_unpublished() -> None:
    """**Loops reports no variables for a draft.** Treating that as "needs
    nothing" sends a blank email — the exact failure, wearing a disguise."""
    with pytest.raises(UnresolvedVariableError, match="unpublished"):
        build_variables([], context())


def test_a_missing_value_is_refused_rather_than_left_blank() -> None:
    """A message with nobody to name cannot fill a template that names them."""
    with pytest.raises(UnresolvedVariableError, match="mentorName"):
        build_variables(["mentorName"], context(mentor_name=""))


def test_a_session_variable_on_a_message_with_no_session_is_refused() -> None:
    """`mentor_approved` has no session. A template asking for its date is a
    template pointed at the wrong message, and that should be loud."""
    no_session = MessageContext(
        recipient_name="Ada",
        recipient_timezone=LAGOS,
        mentor_name="Ada",
        mentee_name="",
    )

    with pytest.raises(UnresolvedVariableError, match="sessionDate"):
        build_variables(["sessionDate"], no_session)


def test_a_link_with_no_configured_app_is_refused() -> None:
    """Better than a link to `/sessions/…` with no host in front of it."""
    with pytest.raises(UnresolvedVariableError):
        build_variables(["sessionUrl"], context(session_id=None))


# --------------------------------------------------------------------------
# The values carried on the row
# --------------------------------------------------------------------------


def test_what_a_person_wrote_comes_from_the_event_not_the_session() -> None:
    """`reason_text` is a fact about the cancellation, unknowable afterwards
    from the session row."""
    built = build_variables(
        ["cancelmessage", "cancelinitiator"],
        context(extras={"reason_text": "I am unwell", "cancel_initiator": "mentor"}),
    )

    assert built["cancelmessage"] == "I am unwell"
    assert built["cancelinitiator"] == "Ada Mentor"


def test_hours_left_is_floored_and_never_negative() -> None:
    """A mentor told less time than they have answers sooner, which is the safe
    direction. Past the deadline it reads zero rather than a negative number."""
    ahead = context(respond_by=dt.datetime.now(dt.UTC) + dt.timedelta(hours=3, minutes=59))
    past = context(respond_by=dt.datetime.now(dt.UTC) - dt.timedelta(hours=2))

    assert build_variables(["hours"], ahead)["hours"] == "3"
    assert build_variables(["hours"], past)["hours"] == "0"


# --------------------------------------------------------------------------
# Values that are legitimately absent (dev outbox, 2026-10-03)
# --------------------------------------------------------------------------
#
# Found by sending every live template through the real notifier: a booking
# with no topic failed `session_requested` on `sessionTopic`, and a decline
# with no reason code failed `request_declined` on `reasonTitle`, so mentors
# were not told of requests and mentees were not told of declines. These are
# values a real event often lacks, so each has one defined fallback. An
# unknown *name* is still refused (above).


def test_a_session_with_no_topic_is_named_by_its_offering() -> None:
    built = build_variables(
        ["sessionTopic", "topic", "sessTopic"],
        context(topic=None, session_type_name="School shortlist"),
    )

    assert built == {
        "sessionTopic": "School shortlist",
        "topic": "School shortlist",
        "sessTopic": "School shortlist",
    }


def test_a_session_with_no_topic_and_no_offering_still_has_a_subject() -> None:
    built = build_variables(["sessionTopic"], context(topic=None, session_type_name=None))

    assert built["sessionTopic"] == SESSION_TOPIC_FALLBACK == "Mentorship session"


def test_a_written_topic_wins_over_the_offering() -> None:
    built = build_variables(["sessionTopic"], context(session_type_name="School shortlist"))

    assert built["sessionTopic"] == "Personal statements"


def test_no_booking_message_is_an_empty_detail_not_a_failed_send() -> None:
    built = build_variables(["sessionDetail", "discuss", "topicDiscuss"], context(detail=None))

    assert built == {"sessionDetail": "", "discuss": "", "topicDiscuss": ""}


def test_no_venue_reads_as_online() -> None:
    assert build_variables(["location"], context(venue=None))["location"] == VENUE_FALLBACK


def test_a_reason_code_reads_as_words() -> None:
    built = build_variables(["reasonTitle"], context(extras={"reason_code": "scheduling_conflict"}))

    assert built["reasonTitle"] == REASON_TITLES[SessionReasonCode.SCHEDULING_CONFLICT]


def test_no_reason_code_reads_as_no_reason_given() -> None:
    built = build_variables(["reasonTitle", "reasonMessage"], context(extras={}))

    assert built == {"reasonTitle": NO_REASON_TITLE, "reasonMessage": ""}


def test_every_reason_code_has_words() -> None:
    """A code added to the enum without wording would fall back silently."""
    assert set(REASON_TITLES) == set(SessionReasonCode)


def test_the_initiator_is_named_by_side_at_send_time() -> None:
    built = build_variables(["cancelInitiator"], context(extras={"cancel_initiator": "mentee"}))

    assert built["cancelInitiator"] == "Bo Mentee"


# --------------------------------------------------------------------------
# Names the live templates use
# --------------------------------------------------------------------------


def test_fname_is_the_recipients_first_name() -> None:
    assert build_variables(["fName"], context(recipient_first_name="Ada"))["fName"] == "Ada"


def test_fname_without_a_first_name_falls_back_to_the_full_name() -> None:
    built = build_variables(["fName"], context(recipient_first_name=None))

    assert built["fName"] == "Ada Mentor"


def test_a_review_names_its_author_and_its_subject_and_links_the_session() -> None:
    built = build_variables(["reviewBy", "reviewFor", "reviewLink"], context())

    assert built == {
        "reviewBy": "Bo Mentee",
        "reviewFor": "Ada Mentor",
        "reviewLink": "https://app.edufurther.org/sessions/01a0-session",
    }


def test_the_book_link_is_explore() -> None:
    assert build_variables(["bookLink"], context())["bookLink"] == (
        "https://app.edufurther.org/explore"
    )


def test_credit_count_comes_from_the_row() -> None:
    built = build_variables(["creditCount"], context(extras={"credit_count": "2"}))

    assert built == {"creditCount": "2"}


def test_credit_count_is_required_where_asked() -> None:
    with pytest.raises(UnresolvedVariableError, match="creditCount"):
        build_variables(["creditCount"], context())


@pytest.mark.parametrize(
    ("carried", "said"), [("1", "1 question"), ("3", "3 questions"), ("0", "")]
)
def test_answered_questions_are_a_count_in_words(carried: str, said: str) -> None:
    """Decision 334: the mentor reads how many questions were answered, never
    the answers; none answered is empty, so the template hides the line."""
    built = build_variables(["answeredQuestions"], context(extras={"answered_questions": carried}))

    assert built == {"answeredQuestions": said}


def test_answered_questions_are_required_where_asked() -> None:
    """Only a new booking's email carries the count; any other asking for it
    is a template pointed at the wrong email."""
    with pytest.raises(UnresolvedVariableError, match="answeredQuestions"):
        build_variables(["answeredQuestions"], context())


def test_every_name_a_live_template_uses_has_a_resolver() -> None:
    """The gap the dev outbox found, closed for every template at once."""
    known = set(RESOLVERS) | set(ALIASES)
    missing = {
        template: sorted(set(names) - known)
        for template, names in live_variables().items()
        if set(names) - known
    }

    assert missing == {}


#: The mapped templates that are about a session, so a bare session fills them.
SESSION_TEMPLATES = sorted(
    member for member in live_variables() if Notification(member) in AUDIENCE
)


@pytest.mark.parametrize("template", SESSION_TEMPLATES)
def test_a_bare_session_fills_every_live_session_template(template: str) -> None:
    """A real booking: no topic, no message, no venue, no reason given."""
    bare = context(
        topic=None,
        detail=None,
        venue=None,
        session_type_name=None,
        respond_by=dt.datetime.now(dt.UTC) + dt.timedelta(hours=5),
        # What every producer of these emails carries, whatever the booking.
        extras={
            "interval": "24 hours",
            "cancel_initiator": "mentor",
            "suggested_starts_at": "2026-11-21T15:00:00+00:00",
            "held_until": "2026-11-20T17:30:00+00:00",
            "reminder_message": "Still keen?",
        },
        notification=Notification(template),
        recipient_role="mentee",
    )

    build_variables(live_variables()[template], bare)


def test_the_session_templates_are_all_there() -> None:
    """A filter that silently dropped templates would make the case above vacuous."""
    assert len(SESSION_TEMPLATES) == len(AUDIENCE) == 15


def test_a_reason_written_without_a_code_has_no_title() -> None:
    """A decline reading "No reason given" above "I'm travelling" contradicts itself."""
    built = build_variables(
        ["reasonTitle", "reasonMessage"], context(extras={"reason_text": "I'm travelling"})
    )

    assert built == {"reasonTitle": "", "reasonMessage": "I'm travelling"}


@pytest.mark.parametrize(
    "name",
    [
        "sessionUrl",
        "dashboardUrl",
        "exploreUrl",
        "inviteUrl",
        "calendarUrl",
        "applicationUrl",
        "adminMentorsUrl",
        "reviewUrl",
    ],
)
def test_a_link_with_no_app_origin_is_refused(name: str) -> None:
    """Codex on #340: with `APP_BASE_URL` unset a link went out as `/explore`,
    which no mail client can open. A message that cannot link should not go."""
    with pytest.raises(UnresolvedVariableError, match=name):
        build_variables([name], context(app_base_url="", extras={"invite_id": "inv-1"}))


def test_other_reads_as_other() -> None:
    """**"Other" is a reason a person picks** (owner, 2026-10-10), so the email
    names it rather than falling back to "No reason given"."""
    built = build_variables(["reasonTitle"], context(extras={"reason_code": "other"}))

    assert built["reasonTitle"] == "Other"


def test_the_approval_email_links_to_the_mentor_application_page() -> None:
    """Mentor Onboarding B3: the approved screen shows there, once."""
    built = build_variables(["applicationUrl"], context(app_base_url="https://app.example.test"))

    assert built == {"applicationUrl": "https://app.example.test/mentor-application"}


def test_the_new_application_email_links_admins_to_the_mentors_page() -> None:
    """Owner, 2026-11-10: the admins' email had no button; it opens the admin
    app's Mentors page, where the application is reviewed."""
    built = build_variables(["adminMentorsUrl"], context(app_base_url="https://app.example.test"))

    assert built == {"adminMentorsUrl": "https://app.example.test/admin/mentors"}


def test_a_decline_carries_its_note_and_reads_empty_without_one() -> None:
    """The reviewer's note is optional, so a decline without one still sends."""
    assert build_variables(["declineReason"], context(extras={"reason": "Add your LinkedIn"})) == {
        "declineReason": "Add your LinkedIn"
    }
    assert build_variables(["declineReason"], context(extras={})) == {"declineReason": ""}


def test_the_team_note_is_carried_and_empty_without_one() -> None:
    """Decision 350: any admin decision's email may carry the team's note;
    one with none, or an email that never has one, fills it empty."""
    note = "Welcome!\nStart with your availability."
    assert build_variables(["teamNote"], context(extras={"team_note": note})) == {"teamNote": note}
    assert build_variables(["teamNote"], context(extras={})) == {"teamNote": ""}


def test_a_reminder_carries_the_mentees_words_from_the_row() -> None:
    """Decision 294: what the mentee wrote is a fact about the reminder, carried
    on the outbox row, and a reminder with no message is not sent blank."""
    built = build_variables(
        ["reminderMessage"], context(extras={"reminder_message": "Still keen, thanks!"})
    )

    assert built == {"reminderMessage": "Still keen, thanks!"}
    with pytest.raises(UnresolvedVariableError, match="reminderMessage"):
        build_variables(["reminderMessage"], context(extras={}))


def test_the_pending_request_link_opens_that_request_in_bookings() -> None:
    """The reminder links the mentor to the request itself, on the Bookings
    page's pending tab, where they can answer it."""
    built = build_variables(
        ["pendingRequestUrl"],
        context(app_base_url="https://app.example.test/", session_id="0190-abc"),
    )

    assert built == {
        "pendingRequestUrl": "https://app.example.test/bookings?tab=pending&booking=0190-abc"
    }
    with pytest.raises(UnresolvedVariableError, match="pendingRequestUrl"):
        build_variables(["pendingRequestUrl"], context(app_base_url=""))
    with pytest.raises(UnresolvedVariableError, match="pendingRequestUrl"):
        build_variables(["pendingRequestUrl"], context(session_id=None))


def test_hours_left_on_a_request_with_no_deadline_counts_to_its_start() -> None:
    """A migrated request has no `respond_by` and lapses at `starts_at`
    (decision 121), so a reminder about one still says how long is left."""
    built = build_variables(
        ["hours"],
        context(
            respond_by=None, starts_at=dt.datetime.now(dt.UTC) + dt.timedelta(hours=5, minutes=30)
        ),
    )

    assert built == {"hours": "5"}


def test_every_time_reads_on_a_twelve_hour_clock() -> None:
    """Owner, 2026-11-10: "3:00 PM" for every reader; noon and midnight too."""
    at = dt.datetime(2026, 9, 1, tzinfo=dt.UTC)
    assert [clock(at.replace(hour=h)) for h in (0, 9, 12, 15)] == [
        "12:00 AM",
        "9:00 AM",
        "12:00 PM",
        "3:00 PM",
    ]


def test_first_credits_carry_their_count_and_an_old_row_sends_without_it() -> None:
    """Decision 323: the count reaches the template; a row queued before it has
    none and sends empty (the box hides) instead of failing; any other credit
    email still refuses without it."""
    granted = context(starts_at=None, notification=Notification.CREDITS_GRANTED)
    filled = build_variables(["creditCount"], replace(granted, extras={"credit_count": 2}))
    assert filled["creditCount"] == "2"
    assert build_variables(["creditCount"], granted)["creditCount"] == ""
    renewed = context(starts_at=None, notification=Notification.CREDITS_RENEWED)
    with pytest.raises(UnresolvedVariableError):
        build_variables(["creditCount"], renewed)


def test_an_answered_count_that_is_not_a_number_refuses_by_name() -> None:
    bad = context(extras={"answered_questions": "three"})
    with pytest.raises(UnresolvedVariableError, match="answeredQuestions"):
        build_variables(["answeredQuestions"], bad)


def test_an_edufurther_video_session_is_named_as_the_app_names_it() -> None:
    """The email's "Where" line uses the product name, not the vendor's (owner, 2026-11-19)."""
    assert VENUE_LABELS["daily"] == "EduFurther video"
    assert VENUE_LABELS["google_meet"] == "Google Meet"


def test_the_thank_you_email_links_to_the_clip_s_review_page_and_its_length() -> None:
    """Decision 372: the staff email opens the clip in the admin app."""
    built = build_variables(
        ["reviewUrl", "clipLength"],
        context(
            app_base_url="https://app.example.test",
            extras={"invite_id": "inv-1", "clip_seconds": "102"},
        ),
    )

    assert built["reviewUrl"].startswith("https://app.example.test/admin/thank-you-videos/inv-1")
    assert built["clipLength"] == "1:42"


def test_a_clip_with_no_known_length_reads_empty_rather_than_holding_the_email() -> None:
    assert build_variables(["clipLength"], context(extras={"clip_seconds": ""})) == {
        "clipLength": ""
    }


@pytest.mark.parametrize(
    ("seconds", "shown"), [(0, "0:00"), (9, "0:09"), (60, "1:00"), (605, "10:05")]
)
def test_a_clip_length_reads_as_a_player_shows_it(seconds: int, shown: str) -> None:
    assert clip_length(seconds) == shown


# --------------------------------------------------------------------------
# The Platform wrap invitation (decision 379)
# --------------------------------------------------------------------------

INVITE = {
    "wrap_path": "/wraps/platform_2026",
    "wrap_sessions": "1240",
    "wrap_mentees": "312",
    "wrap_mentors": "17",
}
WRAP_NAMES = ["wrapUrl", "wrapSessions", "wrapMentees", "wrapMentors"]


def test_the_invitation_links_into_the_app_and_reads_its_figures() -> None:
    built = build_variables(
        WRAP_NAMES,
        context(extras=dict(INVITE), notification=Notification.WRAP_PLATFORM_INVITE),
    )

    assert built["wrapUrl"].startswith("https://app.edufurther.org/wraps/platform_2026?utm_")
    assert "utm_campaign=wrap_platform_invite" in built["wrapUrl"]
    assert (built["wrapSessions"], built["wrapMentees"], built["wrapMentors"]) == (
        "1,240",
        "312",
        "17",
    )


@pytest.mark.parametrize("name", WRAP_NAMES)
def test_an_email_without_the_invitation_s_values_refuses_them(name: str) -> None:
    with pytest.raises(UnresolvedVariableError, match=name):
        build_variables([name], context())


def test_a_queued_path_off_the_app_is_refused_at_send_time() -> None:
    with pytest.raises(UnresolvedVariableError, match="wrapUrl"):
        build_variables(["wrapUrl"], context(extras={**INVITE, "wrap_path": "//evil.example"}))


# --------------------------------------------------------------------------
# The letter's "your letter is ready" email (decision 379)
# --------------------------------------------------------------------------


def test_the_letter_email_links_to_the_members_only_letter() -> None:
    built = build_variables(
        ["letterUrl"],
        context(
            extras={"wrap_path": "/dashboard?wrap=2026"},
            notification=Notification.WRAP_LETTER_READY,
        ),
    )

    assert built["letterUrl"].startswith("https://app.edufurther.org/dashboard?wrap=2026&utm_")
    assert "utm_campaign=wrap_letter_ready" in built["letterUrl"]


def test_a_letter_email_without_its_path_refuses_by_its_own_name() -> None:
    with pytest.raises(UnresolvedVariableError, match="letterUrl"):
        build_variables(["letterUrl"], context())


def test_a_letter_path_off_the_app_is_refused_at_send_time() -> None:
    with pytest.raises(UnresolvedVariableError, match="letterUrl"):
        build_variables(["letterUrl"], context(extras={"wrap_path": "https://evil.example"}))
