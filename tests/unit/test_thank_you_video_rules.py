"""The thank-you invite's own rules (decision 372): which links can exist,
which invites take an upload, and what a ready clip does."""

from __future__ import annotations

import hashlib
import secrets
import uuid

import pytest

from app.domain.enums import ThankYouInviteStatus as S
from app.domain.enums import UploadRefusal
from app.domain.thank_you_videos import (
    LENGTH_SLACK_SECONDS,
    MAX_CLIP_SECONDS,
    TOKEN_HASH_BYTES,
    ClipAction,
    accepts_upload,
    approved_tag_removal,
    clip_refusal,
    invite_passthrough,
    is_invite_passthrough,
    on_clip,
    passthrough_invite,
    token_digest,
    too_long,
    upload_origin,
)
from app.infra.clients.video_host import PASSTHROUGH_MAX_LENGTH


def test_a_link_token_is_stored_as_its_sha256() -> None:
    token = secrets.token_urlsafe(32)

    digest = token_digest(token)

    assert digest == hashlib.sha256(token.encode()).digest()
    assert len(digest) == TOKEN_HASH_BYTES


@pytest.mark.parametrize(
    "token", ["", "short", "a" * 15, "a" * 129, "has space here!!", "a/b" * 8, "é" * 20]
)
def test_a_token_no_link_could_have_has_no_digest(token: str) -> None:
    assert token_digest(token) is None


@pytest.mark.parametrize("token", ["a" * 16, "a" * 128, "Ab0_-" * 4])
def test_the_bounds_are_inclusive(token: str) -> None:
    assert token_digest(token) is not None


@pytest.mark.parametrize(("status", "accepted"), [(s, s is S.INVITED) for s in S])
def test_only_an_invite_still_invited_takes_an_upload(status: S, accepted: bool) -> None:
    assert accepts_upload(status) is accepted


INVITE = uuid.UUID("01900000-0000-7000-8000-000000000001")


def test_an_invite_s_passthrough_names_it_and_reads_back() -> None:
    label = invite_passthrough(INVITE)

    assert label == f"ty-invite:{INVITE}"
    assert len(label) <= PASSTHROUGH_MAX_LENGTH
    assert is_invite_passthrough(label)
    assert passthrough_invite(label) == INVITE


@pytest.mark.parametrize("label", [None, "", "team-video", "TY-INVITE:x", f"x-ty-invite:{INVITE}"])
def test_an_asset_nobody_here_labelled_is_not_ours(label: str | None) -> None:
    assert not is_invite_passthrough(label)
    assert passthrough_invite(label) is None


@pytest.mark.parametrize("label", ["ty-invite:", "ty-invite:not-a-uuid", f"ty-invite:{INVITE}x"])
def test_our_prefix_with_no_invite_id_is_ours_but_names_no_invite(label: str) -> None:
    assert is_invite_passthrough(label)
    assert passthrough_invite(label) is None


def test_a_clip_of_the_invite_s_current_upload_is_recorded_while_invited() -> None:
    assert on_clip(S.INVITED, "up-2", None, "up-2", "a") is ClipAction.RECORD
    # The asset noted at creation, or another, for the same upload: newest wins.
    assert on_clip(S.INVITED, "up-2", "a", "up-2", "a") is ClipAction.RECORD
    assert on_clip(S.INVITED, "up-2", "old", "up-2", "a") is ClipAction.RECORD
    # An event naming no upload, for the asset the current upload noted.
    assert on_clip(S.INVITED, "up-2", "a", None, "a") is ClipAction.RECORD


@pytest.mark.parametrize("status", [S.UPLOADED, S.APPROVED, S.REJECTED])
def test_the_clip_already_recorded_is_a_redelivery(status: S) -> None:
    assert on_clip(status, "up-2", "a", "up-2", "a") is ClipAction.ALREADY_RECORDED


@pytest.mark.parametrize(
    ("status", "current", "recorded", "upload"),
    [
        (S.INVITED, "up-2", None, "up-1"),  # superseded by a retake
        (S.INVITED, "up-2", None, None),  # names no upload
        (S.UPLOADED, "up-2", "a", "up-2"),  # another clip after the recorded one
        (S.APPROVED, "up-2", "a", "up-1"),
        (S.WITHDRAWN, "up-2", "b", "up-2"),  # withdrawn, even its own clip
        (None, None, None, "up-2"),  # no invite at all
    ],
)
def test_any_other_clip_of_ours_is_deleted(
    status: S | None, current: str | None, recorded: str | None, upload: str | None
) -> None:
    assert on_clip(status, current, recorded, upload, "b") is ClipAction.DELETE


def test_a_clip_is_too_long_only_past_the_slack() -> None:
    assert not too_long(None)
    assert not too_long(MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS)
    assert too_long(MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS + 0.5)


def test_a_clip_is_refused_when_the_host_failed_it_or_it_runs_too_long() -> None:
    over = MAX_CLIP_SECONDS + LENGTH_SLACK_SECONDS + 0.5
    assert clip_refusal(errored=True, duration_seconds=None) is UploadRefusal.FAILED
    # A failed clip has no length worth reading: failed wins.
    assert clip_refusal(errored=True, duration_seconds=over) is UploadRefusal.FAILED
    assert clip_refusal(errored=False, duration_seconds=over) is UploadRefusal.TOO_LONG
    # The positive case: a ready clip within the slack, or of unknown length, is kept.
    assert clip_refusal(errored=False, duration_seconds=MAX_CLIP_SECONDS) is None
    assert clip_refusal(errored=False, duration_seconds=None) is None


@pytest.mark.parametrize(
    ("base", "origin"),
    [
        ("https://app.example.test", "https://app.example.test"),
        ("https://app.example.test/", "https://app.example.test"),
        ("https://app.example.test/en/home/", "https://app.example.test"),
        ("http://localhost:3000/x", "http://localhost:3000"),
    ],
)
def test_the_upload_origin_is_scheme_host_and_port_only(base: str, origin: str) -> None:
    assert upload_origin(base) == origin


@pytest.mark.parametrize(
    ("was", "now", "removal"),
    [
        # Becoming approved earns the tag, from any other status.
        (S.UPLOADED, S.APPROVED, False),
        (S.REJECTED, S.APPROVED, False),
        # Leaving approved takes it back.
        (S.APPROVED, S.REJECTED, True),
        (S.APPROVED, S.WITHDRAWN, True),
        # Anything else changes nothing at Emailit.
        (S.APPROVED, S.APPROVED, None),
        (S.UPLOADED, S.REJECTED, None),
        (S.REJECTED, S.REJECTED, None),
        (S.UPLOADED, S.WITHDRAWN, None),
        (S.INVITED, S.WITHDRAWN, None),
    ],
)
def test_the_approved_tag_follows_entering_and_leaving_approved(
    was: S, now: S, removal: bool | None
) -> None:
    assert approved_tag_removal(was, now) is removal
