"""What `test_api_session_types.py` shares with other test modules."""

from __future__ import annotations

#: The public allowlist, pinned once: a field added to the response fails the
#: comparison whatever it is called. `test_api_me_session_types` reads it too.
PUBLIC_FIELDS = {
    "id",
    "name",
    "description",
    "duration_minutes",
    "min_notice_minutes",
    "meeting_venue",
    "service_offerings",
    "application_stages",
    "icon",
    # The intake form a mentee answers when booking (#207).
    "questions",
    # Which one the mentor puts first (#217).
    "is_featured",
    # Onboarding's offering, "Created for you" (Session Types PRD, 2026-10-21).
    "is_starter",
    # How far ahead it can be booked, resolved and clamped (Round 5).
    "booking_window_days",
    # Whether booking is a request, resolved: told before "Send request" (#409).
    "requires_booking_confirmation",
    # This offering's own next free time, as the mentor's (decision 284).
    "next_available_at",
    "next_available_state",
}
