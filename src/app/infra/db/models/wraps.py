"""Year-end wraps: editions, and each mentor's letter words, state and overrides
(decision 379).

No table stores a figure: every number in a wrap is derived on read from the
existing predicates (settled decision #56). An edition holds its window, its
switches (``flags``) and its default words (``content``); the team writes it
through ``scripts/wrap_edition.py``. ``mentor_wrap_content`` and
``mentor_wrap_overrides`` are the team's too. ``mentor_wrap_state`` is the only
table a mentor writes. Deleting a mentor deletes their rows, and so does
account purge; deleting an edition deletes everything under it.
"""

import datetime
import uuid
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Integer,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import WrapAudience, WrapKind, WrapStatus
from app.domain.mentor_stats import Window
from app.domain.wraps import EDITION_KEY_PATTERN, YEARS
from app.infra.db.base import Base, TimestampMixin
from app.infra.db.types import check_is_known, sql_values, str_enum


def _edition_id() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("wrap_editions.id", ondelete="CASCADE"), nullable=False)


def _mentor_id() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)


def _id() -> Mapped[uuid.UUID]:
    return mapped_column(Uuid, primary_key=True, server_default=text("uuid_generate_v7()"))


class WrapEdition(TimestampMixin, Base):
    """One year's wrap of one kind: its window, audience, status and switches."""

    __tablename__ = "wrap_editions"

    id: Mapped[uuid.UUID] = _id()
    key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    kind: Mapped[WrapKind] = mapped_column(str_enum(WrapKind), nullable=False)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The figures' window, half-open in UTC: ``[window_start, window_end)``.
    window_start: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    window_end: Mapped[datetime.datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    audience_rule: Mapped[WrapAudience] = mapped_column(str_enum(WrapAudience), nullable=False)
    status: Mapped[WrapStatus] = mapped_column(
        str_enum(WrapStatus), nullable=False, server_default=text("'draft'")
    )
    #: Which design the app renders this edition in; an archived edition keeps it.
    design_version: Mapped[str] = mapped_column(Text, nullable=False)
    #: The edition's switches; a switch it leaves out takes the code's default.
    flags: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'")
    )
    #: The edition's default words, and the platform wrap's words.
    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'")
    )
    #: The content file's version last loaded; null until the first load.
    content_version: Mapped[str | None] = mapped_column(Text)
    #: When the edition first went live.
    live_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    @property
    def window(self) -> Window:
        """The figures' window as every wrap reader takes it: the one place
        ``[window_start, window_end)`` becomes a `Window`."""
        return Window(self.window_start, self.window_end)

    __table_args__ = (
        # One edition of each kind a year: `GET /public/{year}` reads by year.
        UniqueConstraint("kind", "year", name="uq_wrap_editions_kind_year"),
        CheckConstraint(f"key ~ '{EDITION_KEY_PATTERN}'", name="key_format"),
        CheckConstraint(check_is_known("kind", WrapKind), name="kind_is_known"),
        CheckConstraint(check_is_known("status", WrapStatus), name="status_is_known"),
        CheckConstraint(
            check_is_known("audience_rule", WrapAudience), name="audience_rule_is_known"
        ),
        CheckConstraint(f"year BETWEEN {YEARS.start} AND {YEARS.stop - 1}", name="year_in_range"),
        CheckConstraint("window_end > window_start", name="window_not_empty"),
        CheckConstraint("design_version <> ''", name="design_version_not_empty"),
        CheckConstraint("content_version <> ''", name="content_version_not_empty"),
        CheckConstraint("jsonb_typeof(flags) = 'object'", name="flags_is_object"),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content_is_object"),
        # Live or archived means it went live, and when.
        CheckConstraint(
            f"status NOT IN ({sql_values((WrapStatus.LIVE, WrapStatus.ARCHIVED))}) "
            "OR live_at IS NOT NULL",
            name="live_has_time",
        ),
    )


class MentorWrapContent(TimestampMixin, Base):
    """The team's words for one mentor's letter, replaced whole by each load."""

    __tablename__ = "mentor_wrap_content"

    id: Mapped[uuid.UUID] = _id()
    edition_id: Mapped[uuid.UUID] = _edition_id()
    mentor_id: Mapped[uuid.UUID] = _mentor_id()
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    content_version: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (
        # Mentor first, so the purge's and the cascade's deletes by mentor use it.
        UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_content_mentor_id_edition_id"
        ),
        CheckConstraint("jsonb_typeof(content) = 'object'", name="content_is_object"),
        CheckConstraint("content_version <> ''", name="content_version_not_empty"),
    )


class MentorWrapState(TimestampMixin, Base):
    """What one mentor did with their letter: the only wrap table they write."""

    __tablename__ = "mentor_wrap_state"

    id: Mapped[uuid.UUID] = _id()
    edition_id: Mapped[uuid.UUID] = _edition_id()
    mentor_id: Mapped[uuid.UUID] = _mentor_id()
    first_opened_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    last_scene_key: Mapped[str | None] = mapped_column(Text)
    #: ``{scene_key: answer}`` for each quiz the mentor answered.
    quiz_answers: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'")
    )
    #: Next year's goals: ``{mentees, hours, sessions}``.
    goals: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    goals_set_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    sealed_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))
    banner_dismissed_at: Mapped[datetime.datetime | None] = mapped_column(TIMESTAMP(timezone=True))

    __table_args__ = (
        UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_state_mentor_id_edition_id"
        ),
        CheckConstraint("jsonb_typeof(quiz_answers) = 'object'", name="quiz_answers_is_object"),
        CheckConstraint("goals IS NULL OR jsonb_typeof(goals) = 'object'", name="goals_is_object"),
        # Goals always say when they were set.
        CheckConstraint("(goals IS NULL) = (goals_set_at IS NULL)", name="goals_with_time"),
        CheckConstraint("last_scene_key <> ''", name="last_scene_key_not_empty"),
    )


class MentorWrapOverride(TimestampMixin, Base):
    """The team taking one mentor out of an edition, or hiding scenes for them."""

    __tablename__ = "mentor_wrap_overrides"

    id: Mapped[uuid.UUID] = _id()
    edition_id: Mapped[uuid.UUID] = _edition_id()
    mentor_id: Mapped[uuid.UUID] = _mentor_id()
    excluded: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    hide_scenes: Mapped[list[str]] = mapped_column(
        ARRAY(Text), nullable=False, server_default=text("'{}'")
    )
    #: Why, for the team; may name people, so never logged.
    note: Mapped[str | None] = mapped_column(Text)

    __table_args__ = (
        UniqueConstraint(
            "mentor_id", "edition_id", name="uq_mentor_wrap_overrides_mentor_id_edition_id"
        ),
    )
