"""The embedded call page's two endpoints (decision 393)."""

from __future__ import annotations

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.domain.enums import CallOutcome, CallProblem

__all__ = ["CallReportWrite", "CallTokenRead"]


class CallTokenRead(BaseModel):
    """What daily-js needs to open the call: the room and a token for you."""

    room_url: str = Field(description="The session's Daily room.")
    meeting_token: str = Field(
        description=(
            "A Daily meeting token minted for you, never stored: the mentor's "
            "carries owner rights. Ask for a fresh one on every attempt."
        )
    )
    expires_at: AwareDatetime = Field(
        description="When the token stops working: the session's door closing."
    )


class CallReportWrite(BaseModel):
    """What happened when the call page tried to open the call."""

    model_config = ConfigDict(extra="forbid")

    outcome: CallOutcome
    type: CallProblem | None = Field(
        default=None,
        description=(
            "Why it failed, sent with a failure only. Counted as entry trouble by "
            "this, not by `outcome`: `join_error`, `load_failed`, "
            "`browser_unsupported` and `cam_blocked_site` count; the rest are "
            "recorded only. A failure with none is its outcome's own."
        ),
    )
