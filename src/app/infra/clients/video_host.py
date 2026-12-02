"""Hosting a recorded video: a direct upload, its webhooks, removal, and the
signed token that plays it.

A port and two adapters, following `meetings.RoomsPort`: `MuxVideoHost` and
`NullVideoHost` both satisfy `VideoHostPort`, and `video_host_for` is the one
place either is chosen. The port speaks the platform's own terms
(``video_upload_id``, ``video_asset_id``, ``video_playback_id``, the columns
that hold them) so a second provider changes this file and nothing that calls it.

**Every asset is created with a signed playback policy, always.** A public
playback id plays for anyone holding it, forever; a signed one plays only with
a token minted here, for one id, for a short while. So a video reaches a viewer
only through the platform, which is what makes removal on request a promise
rather than a hope.

Mux's own documentation, read for this file:

- direct upload: mux.com/docs/guides/upload-files-directly and the API
  reference's *Create a new direct upload URL* (``POST /video/v1/uploads``);
- webhook signatures: mux.com/docs/core/verify-webhook-signatures;
- signed playback: mux.com/docs/guides/secure-video-playback;
- removal: the API reference's *Delete an asset* (``DELETE /video/v1/assets/{id}``).

Nothing here logs a secret, a signature, or a token.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hmac
import json
import logging
import math
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import jwt

from app.core.config import Settings
from app.core.errors import ConfigurationError, UpstreamError
from app.infra.clients.ai_router import load_signing_key
from app.infra.clients.meetings import TIMEOUT
from app.infra.clients.scheduler import UntrustedCallbackError
from app.infra.http.client import shared
from app.infra.http.signatures import timestamped_digest
from app.infra.http.upstream import why

__all__ = [
    "API_BASE",
    "DEFAULT_PLAYBACK_LIFETIME",
    "FUTURE_SKEW_SECONDS",
    "MAX_PLAYBACK_LIFETIME",
    "PASSTHROUGH_MAX_LENGTH",
    "PLAYBACK_AUDIENCE",
    "SIGNATURE_HEADER",
    "SIGNATURE_TOLERANCE_SECONDS",
    "DirectUpload",
    "IgnoredVideoEvent",
    "MuxVideoHost",
    "NullVideoHost",
    "UntrustedCallbackError",
    "VideoEvent",
    "VideoEventKind",
    "VideoHostPort",
    "VideoHostUnavailableError",
    "verify_mux_signature",
    "video_host_for",
]

logger = logging.getLogger(__name__)

API_BASE = "https://api.mux.com/video/v1"
PROVIDER = "mux"

SIGNATURE_HEADER = "Mux-Signature"
#: How old a delivery may be: the five minutes Mux's own SDKs allow.
SIGNATURE_TOLERANCE_SECONDS = 300
#: How far ahead of our clock a delivery may claim to be. Clocks drift; a
#: timestamp further ahead than this is not drift.
FUTURE_SKEW_SECONDS = 60
_TIMESTAMP = re.compile(r"[0-9]{1,12}")
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")

#: The token's audience for playing a video (Mux: ``v``; ``t`` is a thumbnail).
PLAYBACK_AUDIENCE = "v"
DEFAULT_PLAYBACK_LIFETIME = dt.timedelta(hours=1)
#: The longest a playback token may live. Deleting an asset on request must
#: actually stop playback: a token outlives nothing it was signed for by more
#: than this, so a removal is final within a day at worst.
MAX_PLAYBACK_LIFETIME = dt.timedelta(hours=24)

#: The most Mux takes in an asset's ``passthrough`` (API reference, *Create a
#: new direct upload URL*: "Max: 255 characters").
PASSTHROUGH_MAX_LENGTH = 255

#: The asset settings every upload is created with: signed playback only,
#: Mux's basic quality, and no larger than 1080p.
NEW_ASSET_SETTINGS: dict[str, Any] = {
    "playback_policies": ["signed"],
    "video_quality": "basic",
    "max_resolution_tier": "1080p",
}

#: An upload or removal could not be made. `core.UpstreamError`, as
#: `meetings.VenueUnavailableError` is, so the transport layer can map it (502).
VideoHostUnavailableError = UpstreamError


class VideoEventKind(StrEnum):
    """The webhook events this platform acts on, in its own words."""

    #: An upload became an asset: links ``video_upload_id`` to ``video_asset_id``.
    ASSET_CREATED = "asset_created"
    #: The asset can be played, under ``video_playback_id``.
    READY = "ready"
    #: The asset could not be processed and never will be.
    ERRORED = "errored"


_KINDS = {
    "video.upload.asset_created": VideoEventKind.ASSET_CREATED,
    "video.asset.ready": VideoEventKind.READY,
    "video.asset.errored": VideoEventKind.ERRORED,
}


@dataclass(frozen=True, slots=True)
class DirectUpload:
    """Where the browser sends the file, once: the URL is a one-time credential
    and is never stored."""

    video_upload_id: str
    upload_url: str


@dataclass(frozen=True, slots=True)
class VideoEvent:
    """A verified delivery this platform acts on."""

    kind: VideoEventKind
    video_upload_id: str | None
    video_asset_id: str | None
    #: The **signed** playback id, on `READY` only; a public one is never taken.
    video_playback_id: str | None = None
    duration_seconds: float | None = None
    #: The label the upload was created with, echoed on its asset: which of
    #: ours it is, or ``None`` for an asset nobody here labelled.
    passthrough: str | None = None


@dataclass(frozen=True, slots=True)
class IgnoredVideoEvent:
    """A verified delivery this platform does not act on, and why.

    Acknowledged rather than refused: Mux retries a refused delivery for a day,
    and retrying a genuine one changes nothing about it.
    """

    type: str
    reason: str


class VideoHostPort(Protocol):
    """What the platform needs of a video host."""

    @property
    def video_provider(self) -> str | None:
        """The value for the ``video_provider`` column; ``None`` unconfigured."""
        ...

    def create_upload(
        self, *, cors_origin: str, passthrough: str | None = None
    ) -> DirectUpload: ...

    def verify_webhook(
        self, body: bytes, headers: Mapping[str, str]
    ) -> VideoEvent | IgnoredVideoEvent: ...

    def delete_asset(self, video_asset_id: str) -> None: ...

    def playback_token(
        self, video_playback_id: str, *, lifetime: dt.timedelta = DEFAULT_PLAYBACK_LIFETIME
    ) -> str: ...


def _signature_parts(header: str) -> tuple[str, list[str]]:
    """``t`` and every ``v1`` from ``t=<seconds>,v1=<hex>``, or a refusal."""
    timestamp: str | None = None
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            raise UntrustedCallbackError("the Mux-Signature header is malformed")
        if key == "t":
            if timestamp is not None:
                raise UntrustedCallbackError("the Mux-Signature header has two timestamps")
            timestamp = value
        elif key == "v1":
            signatures.append(value)
    if timestamp is None or not _TIMESTAMP.fullmatch(timestamp):
        raise UntrustedCallbackError("the Mux-Signature header has no usable timestamp")
    if not signatures or not all(_HEX_DIGEST.fullmatch(sig) for sig in signatures):
        raise UntrustedCallbackError("the Mux-Signature header has no usable signature")
    return timestamp, signatures


def verify_mux_signature(*, secret: str, header: str, body: bytes, now: float) -> None:
    """Prove a delivery came from Mux, recently, or raise `UntrustedCallbackError`.

    Mux signs ``{t}.{raw body}`` with HMAC-SHA256 under the endpoint's secret
    and sends the hex digest as ``v1``. **The raw body is what is verified**,
    never a re-serialised parse. Compared in constant time against every ``v1``
    (more than one is accepted, for a secret being rolled; Mux's page shows
    one). A genuine delivery older than `SIGNATURE_TOLERANCE_SECONDS`, or
    further ahead than `FUTURE_SKEW_SECONDS`, is a replay or a broken clock.
    """
    if not secret:
        raise UntrustedCallbackError("video webhook verification is not configured")
    timestamp, signatures = _signature_parts(header)
    expected = timestamped_digest(secret.encode(), timestamp, body).hex()
    matched = False
    for signature in signatures:
        matched |= hmac.compare_digest(signature, expected)
    if not matched:
        raise UntrustedCallbackError("the webhook signature does not match its body")
    sent = int(timestamp)
    if sent < now - SIGNATURE_TOLERANCE_SECONDS or sent > now + FUTURE_SKEW_SECONDS:
        raise UntrustedCallbackError("the webhook timestamp is outside the tolerance")


def _header(headers: Mapping[str, str], name: str) -> str:
    """A header by name, whatever its case: a plain mapping is not a
    case-insensitive one, and HTTP header names are."""
    wanted = name.lower()
    return next((value for key, value in headers.items() if key.lower() == wanted), "")


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _duration(value: object) -> float | None:
    if not isinstance(value, int | float) or isinstance(value, bool):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def _signed_playback_id(playback_ids: object) -> str | None:
    if not isinstance(playback_ids, list):
        return None
    for entry in playback_ids:
        signed = isinstance(entry, dict) and entry.get("policy") == "signed"
        if signed and (found := _text(entry.get("id"))):
            return found
    return None


def _event(body: bytes) -> VideoEvent | IgnoredVideoEvent:
    """A verified body in the platform's terms, or why it is not acted on."""
    try:
        payload = json.loads(body)
    except ValueError:
        return IgnoredVideoEvent(type="", reason="the body is not JSON")
    if not isinstance(payload, dict):
        return IgnoredVideoEvent(type="", reason="the body is not an event")
    name = str(payload.get("type") or "")
    kind = _KINDS.get(name)
    if kind is None:
        return IgnoredVideoEvent(type=name, reason="not an event this platform uses")
    data = payload.get("data")
    if not isinstance(data, dict):
        return _unreadable(name, "the event has no data")
    if kind is VideoEventKind.ASSET_CREATED:
        upload_id, asset_id = _text(data.get("id")), _text(data.get("asset_id"))
        if upload_id is None or asset_id is None:
            return _unreadable(name, "the upload names no asset")
        settings = data.get("new_asset_settings")
        label = _text(settings.get("passthrough")) if isinstance(settings, dict) else None
        return VideoEvent(
            kind=kind, video_upload_id=upload_id, video_asset_id=asset_id, passthrough=label
        )
    asset_id, upload_id = _text(data.get("id")), _text(data.get("upload_id"))
    if asset_id is None:
        return _unreadable(name, "the event names no asset")
    label = _text(data.get("passthrough"))
    if kind is VideoEventKind.ERRORED:
        return VideoEvent(
            kind=kind, video_upload_id=upload_id, video_asset_id=asset_id, passthrough=label
        )
    playback_id = _signed_playback_id(data.get("playback_ids"))
    if playback_id is None:
        # Only a public id would play without a token: never published.
        return _unreadable(name, "the asset has no signed playback id")
    return VideoEvent(
        kind=kind,
        video_upload_id=upload_id,
        video_asset_id=asset_id,
        video_playback_id=playback_id,
        duration_seconds=_duration(data.get("duration")),
        passthrough=label,
    )


def _unreadable(name: str, reason: str) -> IgnoredVideoEvent:
    """An event we act on, in a shape we cannot: logged, because a video it
    leaves unready is otherwise a silent one."""
    logger.warning("video webhook unreadable", extra={"event_type": name, "reason": reason})
    return IgnoredVideoEvent(type=name, reason=reason)


class NullVideoHost:
    """No video host configured: uploads nothing, verifies nothing."""

    video_provider: str | None = None

    def create_upload(self, *, cors_origin: str, passthrough: str | None = None) -> DirectUpload:
        del cors_origin, passthrough
        raise VideoHostUnavailableError("no video host is configured")

    def verify_webhook(
        self, body: bytes, headers: Mapping[str, str]
    ) -> VideoEvent | IgnoredVideoEvent:
        """Refuses every delivery, as an unconfigured Daily webhook does."""
        del body, headers
        raise UntrustedCallbackError("video webhook verification is not configured")

    def delete_asset(self, video_asset_id: str) -> None:
        raise VideoHostUnavailableError(f"no video host is configured to delete {video_asset_id!r}")

    def playback_token(
        self, video_playback_id: str, *, lifetime: dt.timedelta = DEFAULT_PLAYBACK_LIFETIME
    ) -> str:
        del lifetime
        raise VideoHostUnavailableError(
            f"no video host is configured to play {video_playback_id!r}"
        )


def _private_key(encoded: str) -> Any:
    """Mux's signing key as it gives it, a base64-encoded PEM, parsed."""
    try:
        pem = base64.b64decode(encoded, validate=True).decode("ascii")
    except (binascii.Error, ValueError) as exc:
        raise ConfigurationError("MUX_SIGNING_PRIVATE_KEY is not base64") from exc
    return load_signing_key(pem, setting="MUX_SIGNING_PRIVATE_KEY")


class MuxVideoHost:
    """`VideoHostPort` over Mux Video.

    HTTP Basic with the API token pair, on each request of the process's shared
    client (#370). Every failure becomes `VideoHostUnavailableError`, with Mux's
    own explanation and the token secret cut out of it.
    """

    video_provider: str | None = PROVIDER

    def __init__(
        self,
        *,
        token_id: str,
        token_secret: str,
        webhook_secret: str,
        signing_key_id: str,
        signing_private_key: str,
        client: httpx.Client | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._client = client or shared(TIMEOUT)
        self._auth = httpx.BasicAuth(token_id, token_secret)
        self._token_secret = token_secret
        self._webhook_secret = webhook_secret
        self._key_id = signing_key_id
        self._key = _private_key(signing_private_key)
        self._clock = clock

    def create_upload(self, *, cors_origin: str, passthrough: str | None = None) -> DirectUpload:
        """A one-time upload URL for one file from ``cors_origin``'s browser.
        ``passthrough`` labels the asset it becomes, echoed on its webhooks."""
        settings = dict(NEW_ASSET_SETTINGS)
        if passthrough is not None:
            if len(passthrough) > PASSTHROUGH_MAX_LENGTH:
                raise ValueError(f"a passthrough is at most {PASSTHROUGH_MAX_LENGTH} characters")
            settings["passthrough"] = passthrough
        response = self._call(
            "POST",
            "/uploads",
            json={"cors_origin": cors_origin, "new_asset_settings": settings},
        )
        data = self._data(response, "/uploads")
        upload_id, url = _text(data.get("id")), _text(data.get("url"))
        if upload_id is None or url is None:
            raise VideoHostUnavailableError("mux /uploads returned no id or url")
        return DirectUpload(video_upload_id=upload_id, upload_url=url)

    def verify_webhook(
        self, body: bytes, headers: Mapping[str, str]
    ) -> VideoEvent | IgnoredVideoEvent:
        """The verified event, or `UntrustedCallbackError` before anything is read."""
        verify_mux_signature(
            secret=self._webhook_secret,
            header=_header(headers, SIGNATURE_HEADER),
            body=body,
            now=self._clock(),
        )
        return _event(body)

    def delete_asset(self, video_asset_id: str) -> None:
        """Removes the asset and every playback id on it. Already gone (404) is
        removed: a retried removal must not fail on its own success."""
        self._call("DELETE", f"/assets/{quote(video_asset_id, safe='')}", missing_ok=True)

    def playback_token(
        self, video_playback_id: str, *, lifetime: dt.timedelta = DEFAULT_PLAYBACK_LIFETIME
    ) -> str:
        """An RS256 JWT that plays one signed playback id until it expires.

        ``kid`` goes in the header, as Mux's Python example puts it, and in the
        claims, as its claims table lists it. The lifetime should outlast the
        video, or playback stops partway, and may not pass
        `MAX_PLAYBACK_LIFETIME`, so a removal stops playback within it.
        """
        if lifetime <= dt.timedelta(0):
            raise ValueError("a playback token needs a positive lifetime")
        if lifetime > MAX_PLAYBACK_LIFETIME:
            raise ValueError("a playback token's lifetime may not exceed MAX_PLAYBACK_LIFETIME")
        claims = {
            "sub": video_playback_id,
            "aud": PLAYBACK_AUDIENCE,
            "exp": int(self._clock() + lifetime.total_seconds()),
            "kid": self._key_id,
        }
        return jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": self._key_id})

    def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        missing_ok: bool = False,
    ) -> httpx.Response:
        try:
            response = self._client.request(method, f"{API_BASE}{path}", json=json, auth=self._auth)
            if missing_ok and response.status_code == httpx.codes.NOT_FOUND:
                return response
            response.raise_for_status()
        except httpx.HTTPError as exc:
            reason = why(exc, secret=self._token_secret)
            raise VideoHostUnavailableError(f"mux {method} {path} failed: {reason}") from exc
        return response

    def _data(self, response: httpx.Response, path: str) -> dict[str, Any]:
        try:
            payload = response.json()
        except ValueError as exc:
            reason = why(exc, response, secret=self._token_secret)
            raise VideoHostUnavailableError(f"mux {path} unreadable: {reason}") from exc
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            raise VideoHostUnavailableError(f"mux {path} returned no data")
        return data


def video_host_for(settings: Settings) -> VideoHostPort:
    """Mux when it is configured, else the null host. The one place either is
    chosen; `Settings` holds the five values all or none."""
    if (
        settings.mux_token_id is None
        or settings.mux_token_secret is None
        or settings.mux_webhook_secret is None
        or settings.mux_signing_key_id is None
        or settings.mux_signing_private_key is None
    ):
        return NullVideoHost()
    return MuxVideoHost(
        token_id=settings.mux_token_id,
        token_secret=settings.mux_token_secret.get_secret_value(),
        webhook_secret=settings.mux_webhook_secret.get_secret_value(),
        signing_key_id=settings.mux_signing_key_id,
        signing_private_key=settings.mux_signing_private_key.get_secret_value(),
    )
