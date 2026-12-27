"""Requests sent from the public site's forms (PRD 36)."""

import datetime
import uuid

from sqlalchemy import TIMESTAMP, CheckConstraint, Text, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums import SiteRequestKind
from app.infra.db.base import Base
from app.infra.db.types import check_is_known, str_enum


class SiteRequest(Base):
    """One form somebody outside the platform sent. Insert only, and deleted
    after a set time: it holds a stranger's name and address."""

    __tablename__ = "site_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid, primary_key=True, server_default=text("uuid_generate_v7()")
    )
    kind: Mapped[SiteRequestKind] = mapped_column(str_enum(SiteRequestKind), nullable=False)
    #: The form's answers, checked by the endpoint before they are stored.
    payload: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    #: Who to answer, and what a request to be forgotten is found by.
    contact_email: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("now()")
    )

    __table_args__ = (
        CheckConstraint(check_is_known("kind", SiteRequestKind), name="kind_is_known"),
        CheckConstraint("contact_email = lower(contact_email)", name="contact_email_is_lowercase"),
        CheckConstraint("jsonb_typeof(payload) = 'object'", name="payload_is_object"),
    )
