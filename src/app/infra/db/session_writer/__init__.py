"""Writing sessions: booking, transitions, attendance, meetings, reminders and
suggested times.

One module per area, split from a single file that neared the 900-code-line
limit. Every name a caller used is re-exported here, so imports did not change.
"""

from __future__ import annotations

from app.infra.db.session_writer.attendance import (
    confirm_presence,
    door_row,
    entry_row,
    observe_departure,
    observe_presence,
    presence_to_confirm,
    record_arrival,
    settle_attendance,
)
from app.infra.db.session_writer.booking import (
    DOUBLE_BOOKED,
    book_session,
    mentor_to_book_with,
)
from app.infra.db.session_writer.call_reports import clear_camera_report, report_call
from app.infra.db.session_writer.follow_ups import (
    FollowUps,
    follow_ups_for,
    migrated_to_confirm,
    on_confirmed,
    on_ended,
    retry_releases,
    set_up_session,
)
from app.infra.db.session_writer.meet_fallback import (
    MovePlan,
    move_to_meet,
    plan_move_to_meet,
)
from app.infra.db.session_writer.meetings import add_meet_link, make_way_in, patch_meet
from app.infra.db.session_writer.minutes import measure_minutes
from app.infra.db.session_writer.reminders import (
    REMINDER_CALLBACK_PATH,
    remind_before_session,
    remind_if_still_waiting,
    remind_unreviewed,
    schedule_session_reminders,
    upcoming_confirmed,
)
from app.infra.db.session_writer.suggestions import (
    remind_suggestion,
    suggest_time,
)
from app.infra.db.session_writer.transitions import (
    end_for_move,
    expire_requests,
    mentor_to_move_with,
    transition,
)

__all__ = [
    "DOUBLE_BOOKED",
    "REMINDER_CALLBACK_PATH",
    "FollowUps",
    "MovePlan",
    "add_meet_link",
    "book_session",
    "clear_camera_report",
    "confirm_presence",
    "door_row",
    "end_for_move",
    "entry_row",
    "expire_requests",
    "follow_ups_for",
    "make_way_in",
    "measure_minutes",
    "mentor_to_book_with",
    "mentor_to_move_with",
    "migrated_to_confirm",
    "move_to_meet",
    "observe_departure",
    "observe_presence",
    "on_confirmed",
    "on_ended",
    "patch_meet",
    "plan_move_to_meet",
    "presence_to_confirm",
    "record_arrival",
    "remind_before_session",
    "remind_if_still_waiting",
    "remind_suggestion",
    "remind_unreviewed",
    "report_call",
    "retry_releases",
    "schedule_session_reminders",
    "set_up_session",
    "settle_attendance",
    "suggest_time",
    "transition",
    "upcoming_confirmed",
]
