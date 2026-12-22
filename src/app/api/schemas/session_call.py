"""The embedded call page's two endpoints (decision 393)."""

from __future__ import annotations

from collections.abc import Iterable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.domain.attendance import COUNTED_CALL_PROBLEMS
from app.domain.enums import CallOutcome, CallProblem

__all__ = ["CallReportWrite", "CallTokenRead", "problems_named"]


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


def problems_named(problems: Iterable[CallProblem]) -> str:
    """The problems as sorted inline code joined by commas and "and": how the
    contract names a list, written from the domain's sets so it cannot drift."""
    named = [f"`{problem.value}`" for problem in sorted(problems)]
    return named[0] if len(named) == 1 else ", ".join(named[:-1]) + " and " + named[-1]


class CallReportWrite(BaseModel):
    """What happened when the call page tried to open the call."""

    model_config = ConfigDict(extra="forbid")

    outcome: CallOutcome
    type: CallProblem | None = Field(
        default=None,
        description=(
            "Why it failed, sent with a failure only. Counted as entry trouble by "
            f"this, not by `outcome`: {problems_named(COUNTED_CALL_PROBLEMS)} "
            "count; the rest are recorded only. A failure with none is its "
            "outcome's own."
        ),
    )
