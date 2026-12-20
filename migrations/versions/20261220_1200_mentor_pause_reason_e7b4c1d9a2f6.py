"""Mentor pause reason: why a mentor paused themselves (decision 390).

- ``mentor_profiles.pause_reason``: nullable ``text``, one of
  ``domain.enums.PauseReason`` at the time of writing (copied as literals, since
  a migration must not change when the domain does), and only while unlisted.
- ``mentor_profiles.pause_note``: nullable ``text``, at most 280 characters,
  only beside a reason.

On the profile rather than the pause event, as ``return_on`` is (``b7c41e9a2d58``):
the reason is the current pause's mutable state, and changing it must not
append an event. **``apply_mentor_status`` also clears both on a ``listed``
event**, so every way a pause ends ends its reason too.

Expand only: both columns are null on every existing row, and nothing reads or
writes them until the code that does ships. A nullable column with no default
rewrites nothing, and the table is small, so each ``CHECK`` is added and
validated at once, as ``e5a71c9b382d`` does.

**Downgrade** restores the previous function body, then drops both columns.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e7b4c1d9a2f6"
down_revision: str | Sequence[str] | None = "c3e9a17b52d4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "mentor_profiles"

CHECKS = {
    "ck_mentor_profiles_pause_reason_is_known": (
        "pause_reason IN ('work_or_study', 'travel_or_time_off', 'too_many_requests', "
        "'too_few_requests', 'taking_a_break', 'other')"
    ),
    "ck_mentor_profiles_pause_reason_while_unlisted": (
        "pause_reason IS NULL OR listing_status = 'unlisted'"
    ),
    "ck_mentor_profiles_pause_note_has_reason": "pause_note IS NULL OR pause_reason IS NOT NULL",
    "ck_mentor_profiles_pause_note_length": "char_length(pause_note) <= 280",
}

#: The projection, with a `listed` event also ending the pause's reason.
APPLY_MENTOR_STATUS = """
CREATE OR REPLACE FUNCTION apply_mentor_status() RETURNS trigger AS $$
BEGIN
    IF NEW.status_type IN ('approved', 'declined') THEN
        UPDATE mentor_profiles
           SET approval_status = NEW.status_type
         WHERE user_id = NEW.mentor_user_id;
    ELSIF NEW.status_type = 'listed' THEN
        -- Any listing ends a pause, so its return date, reminder and reason go too.
        UPDATE mentor_profiles
           SET listing_status = NEW.status_type,
               return_on = NULL,
               return_reminder_stage = NULL,
               pause_reason = NULL,
               pause_note = NULL
         WHERE user_id = NEW.mentor_user_id;
    ELSE
        UPDATE mentor_profiles
           SET listing_status = NEW.status_type
         WHERE user_id = NEW.mentor_user_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

#: The body `b7c41e9a2d58` installed, restored by `downgrade`.
APPLY_MENTOR_STATUS_PREVIOUS = """
CREATE OR REPLACE FUNCTION apply_mentor_status() RETURNS trigger AS $$
BEGIN
    IF NEW.status_type IN ('approved', 'declined') THEN
        UPDATE mentor_profiles
           SET approval_status = NEW.status_type
         WHERE user_id = NEW.mentor_user_id;
    ELSIF NEW.status_type = 'listed' THEN
        -- Any listing ends a pause, so its return date and reminder go too.
        UPDATE mentor_profiles
           SET listing_status = NEW.status_type,
               return_on = NULL,
               return_reminder_stage = NULL
         WHERE user_id = NEW.mentor_user_id;
    ELSE
        UPDATE mentor_profiles
           SET listing_status = NEW.status_type
         WHERE user_id = NEW.mentor_user_id;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.execute("SET lock_timeout = '3s'")
    op.add_column(TABLE, sa.Column("pause_reason", sa.Text(), nullable=True))
    op.add_column(TABLE, sa.Column("pause_note", sa.Text(), nullable=True))
    for name, body in CHECKS.items():
        # `op.f`: the name is already rendered, so the convention must not prefix it again.
        op.create_check_constraint(op.f(name), TABLE, body)
    op.execute(APPLY_MENTOR_STATUS)


def downgrade() -> None:
    """Restore the projection, then drop both columns; a pause then records no
    reason, as before 390."""
    op.execute("SET lock_timeout = '3s'")
    op.execute(APPLY_MENTOR_STATUS_PREVIOUS)
    op.drop_column(TABLE, "pause_note")
    op.drop_column(TABLE, "pause_reason")
