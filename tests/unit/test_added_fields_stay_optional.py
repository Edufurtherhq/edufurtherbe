"""Fields added to a response after the frontend shipped stay out of `required`.

The frontend's CI pulls the published spec on every run, and its fixtures build
these objects by hand. A field added as required turns its `main` red the moment
the spec publishes, before it can add the field: TypeScript rejects a property
the spec does not yet know. Optional, and always sent (FE, 2026-10-09).
"""

from __future__ import annotations

from typing import Any

import pytest

#: Each schema, and the fields added to it after the frontend first consumed it.
ADDED = {
    "PartyRead": ("in_room_at", "in_room", "degree", "institution", "cover_color", "cover_art"),
    # The cover on every card that shows an avatar (owner, 2026-10-20).
    "MentorSummaryRead": ("cover_color", "cover_art"),
    "SessionRead": (
        "mentee_attendance_sessions",
        "refund_until",
        "missed_reason_sent",
        # Who cancelled (FE bookings request #11).
        "cancelled_by",
        "reminder_sent_at",
    ),
    "UserRead": (
        "mentee_cancel_refund_hours",
        "onboarding",
        "languages",
        "links",
        # The effective session-type limit, mentors only (decision 286).
        "session_type_limit",
        # The strongest live admin grant (decision 297).
        "admin_role",
        # Whether the caller may preview as a user (decision 309).
        "can_preview_as_user",
    ),
    # Whether a preview withheld the message's contents (decision 314).
    "MessageRead": ("hidden_in_preview",),
    "LastRead": ("hidden_in_preview",),
    "GoalRead": ("field_of_study", "schools"),
    # New with the goal's schools (Mentee Settings PRD): the link is optional.
    "GoalSchoolRead": ("institution_id", "institution_name"),
    "OnboardingStatusRead": ("last_step",),
    # Each offering's own next free time (decision 284).
    "SessionTypeRead": (
        "requires_booking_confirmation",
        "next_available_at",
        "next_available_state",
        # Onboarding's offering, "Created for you" (decision 291).
        "is_starter",
    ),
    # Whether the offering follows the mentor's venue, owner view only (decision 289).
    "OwnSessionTypeRead": ("meeting_venue_inherited", "is_starter"),
    # Where a choice question's options come from (decision 291).
    "QuestionRead": ("options_source",),
    "SessionAnswerRead": ("answered", "required"),
    # New with the mentor dashboard (decision 246): every figure optional from
    # the start. The window's bounds and the two blocks are required.
    "MentorStatsRead": (
        "window_days",
        "current_streak",
        # The calendar month (Mentor Home).
        "this_month",
    ),
    "MentorStatsWindowRead": (
        "completed_sessions",
        "mentoring_minutes",
        "mentees_mentored",
        "attendance_rate",
        "missed_by_mentor",
        "missed_by_mentee",
        "mentees_left_waiting",
        "cancelled_by_mentor",
        "review_count",
        "average_rating",
    ),
    # New with the mentee dashboard (decision 249), the same shape.
    "MenteeStatsRead": (
        "sessions_held",
        "mentors_met",
        "minutes_of_guidance",
        "missed_sessions",
        "missed_window_days",
        "window_days",
        # What the invite unlock waits for (decision 295).
        "sessions_attended",
        # The calendar month (Mentee Home).
        "this_month",
    ),
    "MenteeStatsWindowRead": ("completed_sessions", "minutes"),
    # New with the profile link figures (decision 353), on the same terms: the
    # days and the two blocks are required, every figure optional.
    "MentorLinkStatsRead": ("window_days",),
    "MentorLinkStatsWindowRead": (
        "visits",
        "visits_by_via",
        "top_referrers",
        "shares",
        "shares_by_method",
    ),
    # New with the monthly chart (decision 247), on the same terms.
    "MentorMonthlyStatsRead": ("months",),
    "MentorMonthRead": (
        "completed_sessions",
        "missed_by_mentor",
        "cancelled_by_mentor",
        "cancelled_by_mentee",
        "cancelled_by_other",
    ),
    # New with `/me/mentors` (decision 248), as decision 246's models: the id,
    # the order and the state are required, everything else optional.
    "MetMentorRead": (
        "slug",
        "first_name",
        "last_name",
        "avatar_url",
        "avatar_focus",
        "degree",
        "institution",
        "session_count",
        "cover_color",
        "cover_art",
        # Mentee Home's "Next on" and "No open times yet".
        "next_session_at",
        "unavailable_reason",
    ),
    # The mentor dashboard's review quote (decision 251).
    "OwnReviewRead": ("session_type",),
    # Reviews by service offering (decision 283).
    "MentorReviewRead": ("service_offerings",),
    "ReviewSummaryRead": ("review_topics",),
    # The invite landing (decision 256): `inviter` is required, its two
    # fields optional.
    "InviterRead": ("first_name", "avatar_url"),
    # Where the owner is from, on their own `/me` (Mentee Onboarding v5, #6).
    "UserProfileRead": ("origin_country", "about_me_drafted_at", "current_country"),
    # New with mentor matching (decision 265): the card, the reasons list, the
    # list and the verdict are required; every other field optional from the start.
    "MentorMatchRead": ("level", "study_country"),
    "MentorMatchesRead": ("for_mentor_bookable",),
    "MatchBasisRead": ("degree", "field", "country", "origin"),
    "DegreeBasisRead": ("id", "label", "raw"),
    # Where a mentor's bio came from, in their own view only (decision 267).
    "MentorPublicRead": (
        "about_me_drafted_at",
        "guide_countries",
        "links",
        # When the current approval was granted, owner only (Mentor Home).
        "approved_at",
        # Whether the viewer may message this mentor (decision 302).
        "can_message",
    ),
    # A mentor application's state, in the owner's view (Mentor Onboarding B2).
    "MentorProfileRead": (
        # The mentor's own pause reason (decision 390).
        "pause_reason",
        "pause_note",
        "submitted_at",
        "approved_seen_at",
        "review_note",
        "reviewed_at",
        # The platform's response window (decision 278).
        "response_window_hours",
        # Where the mentor can guide mentees towards (decision 276), as on the public read.
        "guide_countries",
    ),
    # The zone the analytics window was read in (decision 335).
    "WindowRead": ("tz",),
    # Layered funnels and the figures beside them (decision 338), and the
    # median time beside every funnel (decision 351).
    "FunnelStepRead": ("layer", "median_seconds_from_previous"),
    "AnalyticsFunnelRead": ("figures", "median_seconds_to_complete"),
    # Weekly and monthly active users from this database (decision 342).
    "SubTracksRead": ("weekly_active_users", "monthly_active_users", "stickiness"),
    # Active members by role and the weekly trend (decision 343).
    "AnalyticsOverviewRead": ("active_members", "minutes"),
    # Delivery rate (decision 384).
    "AnalyticsSessionsRead": ("delivery", "least_reliable"),
    # Mentor reliability on the drawer (decision 385).
    "AdminMentorStatsRead": ("reliability",),
    # What the mentor missed, by kind (decision 385, the drawer's design).
    "ReliabilityRead": ("mentor_absent", "late_cancel", "expired"),
    # Delivering mentors and help areas (decision 386).
    "AnalyticsSupplyRead": ("by_help_area", "mentors"),
    # The previous period, for the change lines under the two tiles.
    "SupplyMentorsRead": ("active_previous", "top_share_previous"),
    # The first full day of recorded activity (decision 343).
    "ActiveMembersRead": ("history_from",),
    # The mentor's own reason for pausing, and their return date (decision 390).
    "AdminMentorRowRead": ("mentor_pause_reason", "mentor_pause_note", "return_on", "cover_art"),
    "AdminMentorRead": ("mentor_pause_reason", "mentor_pause_note", "return_on", "cover_art"),
    # The cover's art on the admin cards, as every other card sends it (audit PR 12).
    "AdminMenteeRead": ("cover_art",),
    "AdminNoteAuthorRead": ("cover_art",),
    "AdminPausedRead": ("mentor_reason", "mentor_note", "return_on"),
}


@pytest.mark.parametrize(("schema", "fields"), ADDED.items())
def test_an_added_field_is_not_required(
    schema: str, fields: tuple[str, ...], openapi_spec: dict[str, Any]
) -> None:
    spec = openapi_spec["components"]["schemas"][schema]

    assert set(fields) <= set(spec["properties"])
    assert not set(fields) & set(spec.get("required", []))


#: Added fields the frontend's generator must type as optional. It types a
#: property with a spec `default` as always sent, so these publish none, though
#: the response always sends them (owner, 2026-10-20).
NO_DEFAULT = {
    "MentorSummaryRead": ("cover_art",),
    "PartyRead": ("cover_art",),
    "MetMentorRead": ("cover_art",),
}


@pytest.mark.parametrize(("schema", "fields"), NO_DEFAULT.items())
def test_an_added_field_publishes_no_default(
    schema: str, fields: tuple[str, ...], openapi_spec: dict[str, Any]
) -> None:
    spec = openapi_spec["components"]["schemas"][schema]

    assert not [field for field in fields if "default" in spec["properties"][field]]
