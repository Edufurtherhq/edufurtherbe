"""The video host: Mux's direct upload, its webhook signature, removal, and the
signed playback token.

Mux signs ``{t}.{raw body}`` with HMAC-SHA256 under the endpoint's secret and
sends ``Mux-Signature: t=<unix seconds>,v1=<hex digest>``
(mux.com/docs/core/verify-webhook-signatures). A verified ``video.asset.ready``
is what makes a video playable, so every refusal is pinned here. Mux is an
`httpx.MockTransport`; the token is decoded with the public half of a keypair
made here, as Mux would.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import json
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pydantic import ValidationError

from app.core.config import Settings
from app.core.errors import ConfigurationError, UpstreamError
from app.infra.clients import video_host as video_host_module
from app.infra.clients.video_host import (
    API_BASE,
    DEFAULT_PLAYBACK_LIFETIME,
    FUTURE_SKEW_SECONDS,
    MAX_PLAYBACK_LIFETIME,
    PLAYBACK_AUDIENCE,
    SIGNATURE_TOLERANCE_SECONDS,
    DirectUpload,
    IgnoredVideoEvent,
    MuxVideoHost,
    NullVideoHost,
    UntrustedCallbackError,
    VideoEvent,
    VideoEventKind,
    VideoHostPort,
    verify_mux_signature,
    video_host_for,
)

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
)
#: As Mux hands it over: the PEM, base64-encoded on one line.
PRIVATE_KEY_B64 = base64.b64encode(PRIVATE_PEM).decode()
PUBLIC_PEM = _KEY.public_key().public_bytes(
    serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
)

SECRET = "mux-test-webhook-secret"  # noqa: S105 - a test stand-in
TOKEN_ID = "mux-token-id"  # noqa: S105 - a test stand-in
TOKEN_SECRET = "mux-token-secret"  # noqa: S105 - a test stand-in
KEY_ID = "mux-signing-key-id"
NOW = 1_764_000_000.0


def sign(body: bytes, *, secret: str = SECRET, timestamp: int | str = int(NOW)) -> str:
    """The header Mux would send for this body."""
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={digest.hexdigest()}"


def ready_body(**data: Any) -> bytes:
    asset = {
        "id": "asset-1",
        "status": "ready",
        "upload_id": "upload-1",
        "duration": 93.4,
        "playback_ids": [{"id": "playback-1", "policy": "signed"}],
    } | data
    return json.dumps(
        {"type": "video.asset.ready", "object": {"type": "asset", "id": "asset-1"}, "data": asset}
    ).encode()


BODY = ready_body()


class Recorder:
    """Every request Mux received, answered by ``respond``."""

    def __init__(self, respond: Any) -> None:
        self.seen: list[httpx.Request] = []
        self._respond = respond

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        return self._respond(request)  # type: ignore[no-any-return]


def mux(respond: Any = None, *, clock: float = NOW) -> tuple[MuxVideoHost, Recorder]:
    recorder = Recorder(respond or (lambda _: httpx.Response(200, json={"data": {}})))
    host = MuxVideoHost(
        token_id=TOKEN_ID,
        token_secret=TOKEN_SECRET,
        webhook_secret=SECRET,
        signing_key_id=KEY_ID,
        signing_private_key=PRIVATE_KEY_B64,
        client=httpx.Client(transport=httpx.MockTransport(recorder)),
        clock=lambda: clock,
    )
    return host, recorder


# --------------------------------------------------------------------------
# The webhook signature (Tier 1)
# --------------------------------------------------------------------------


def verify(header: str, body: bytes = BODY, *, now: float = NOW, secret: str = SECRET) -> None:
    verify_mux_signature(secret=secret, header=header, body=body, now=now)


def test_a_correctly_signed_delivery_is_accepted() -> None:
    """The positive case: without it every refusal below could be a verifier
    that refuses everything."""
    verify(sign(BODY))


def test_a_delivery_signed_with_another_secret_is_refused() -> None:
    with pytest.raises(UntrustedCallbackError):
        verify(sign(BODY, secret="someone-elses-secret"))  # noqa: S106


def test_a_tampered_body_is_refused() -> None:
    header = sign(BODY)
    with pytest.raises(UntrustedCallbackError):
        verify(header, BODY.replace(b"playback-1", b"playback-2"))


def test_a_signature_for_another_timestamp_is_refused() -> None:
    """The timestamp is signed too: moving it forward to pass the freshness
    check breaks the signature."""
    _, v1 = sign(BODY, timestamp=int(NOW) - 3600).split(",")
    with pytest.raises(UntrustedCallbackError):
        verify(f"t={int(NOW)},{v1}")


@pytest.mark.parametrize(
    "header",
    [
        "",
        "garbage",
        "t=,v1=",
        f"t={int(NOW)}",
        "v1=" + "a" * 64,
        f"t={int(NOW)},v1=not-hex",
        f"t={int(NOW)},v1={'a' * 63}",
        f"t=12.5,v1={'a' * 64}",
        f"t=-1,v1={'a' * 64}",
        f"t={int(NOW)},t={int(NOW)},v1={'a' * 64}",
        f"t={int(NOW)};v1={'a' * 64}",
        "t=١٢,v1=" + "a" * 64,
    ],
)
def test_a_missing_or_malformed_header_is_refused(header: str) -> None:
    with pytest.raises(UntrustedCallbackError):
        verify(header)


def test_a_stale_delivery_is_refused_even_when_correctly_signed() -> None:
    """A replay of a captured delivery: the signature is genuine, the moment
    is not."""
    stale = int(NOW) - SIGNATURE_TOLERANCE_SECONDS - 1
    with pytest.raises(UntrustedCallbackError):
        verify(sign(BODY, timestamp=stale))


def test_a_delivery_at_the_edge_of_the_tolerance_is_accepted() -> None:
    verify(sign(BODY, timestamp=int(NOW) - SIGNATURE_TOLERANCE_SECONDS))
    verify(sign(BODY, timestamp=int(NOW) + FUTURE_SKEW_SECONDS))


def test_a_delivery_from_the_future_is_refused() -> None:
    ahead = int(NOW) + FUTURE_SKEW_SECONDS + 1
    with pytest.raises(UntrustedCallbackError):
        verify(sign(BODY, timestamp=ahead))


def test_any_v1_signature_may_match() -> None:
    """During a secret roll Mux may sign twice; one good signature is enough,
    and a header of only bad ones is still refused."""
    good = sign(BODY).split(",")[1]
    verify(f"t={int(NOW)},v1={'0' * 64},{good}")
    verify(f"t={int(NOW)},{good},v1={'0' * 64}")
    with pytest.raises(UntrustedCallbackError):
        verify(f"t={int(NOW)},v1={'0' * 64},v1={'1' * 64}")


def test_an_empty_secret_refuses_everything() -> None:
    """An HMAC under an empty key is one any caller can compute."""
    with pytest.raises(UntrustedCallbackError):
        verify(sign(BODY, secret=""), secret="")


def test_the_comparison_is_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """The match goes through `hmac.compare_digest`, never `==`, which would
    leak how many leading characters of a forgery were right."""
    calls: list[tuple[object, object]] = []
    real = hmac.compare_digest

    def spy(a: Any, b: Any) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(video_host_module.hmac, "compare_digest", spy)
    verify(sign(BODY))

    assert calls
    with pytest.raises(UntrustedCallbackError):
        verify(sign(BODY, secret="wrong"))  # noqa: S106


# --------------------------------------------------------------------------
# The webhook event
# --------------------------------------------------------------------------


def deliver(body: bytes, **headers: str) -> VideoEvent | IgnoredVideoEvent:
    host, _ = mux()
    return host.verify_webhook(body, headers or {"mux-signature": sign(body)})


def test_a_ready_asset_is_read_in_our_own_terms() -> None:
    assert deliver(BODY) == VideoEvent(
        kind=VideoEventKind.READY,
        video_upload_id="upload-1",
        video_asset_id="asset-1",
        video_playback_id="playback-1",
        duration_seconds=93.4,
    )


def test_the_header_is_found_whatever_its_case() -> None:
    assert isinstance(deliver(BODY, **{"Mux-Signature": sign(BODY)}), VideoEvent)


def test_an_unsigned_delivery_is_refused_before_it_is_read() -> None:
    with pytest.raises(UntrustedCallbackError):
        deliver(BODY, other="header")


def test_a_stale_delivery_is_refused_by_the_adapter_clock() -> None:
    host, _ = mux(clock=NOW + SIGNATURE_TOLERANCE_SECONDS + 1)
    with pytest.raises(UntrustedCallbackError):
        host.verify_webhook(BODY, {"mux-signature": sign(BODY)})


def test_an_upload_that_made_its_asset_links_the_two() -> None:
    body = json.dumps(
        {
            "type": "video.upload.asset_created",
            "data": {"id": "upload-1", "asset_id": "asset-1", "status": "asset_created"},
        }
    ).encode()

    assert deliver(body) == VideoEvent(
        kind=VideoEventKind.ASSET_CREATED, video_upload_id="upload-1", video_asset_id="asset-1"
    )


def test_an_errored_asset_is_reported() -> None:
    body = json.dumps(
        {
            "type": "video.asset.errored",
            "data": {"id": "asset-1", "upload_id": "upload-1", "status": "errored"},
        }
    ).encode()

    assert deliver(body) == VideoEvent(
        kind=VideoEventKind.ERRORED, video_upload_id="upload-1", video_asset_id="asset-1"
    )


def test_only_a_signed_playback_id_is_taken() -> None:
    """A public playback id plays without a token: never stored, and a ready
    asset with only a public one is ignored rather than published."""
    mixed = ready_body(
        playback_ids=[
            {"id": "public-1", "policy": "public"},
            {"id": "signed-1", "policy": "signed"},
        ]
    )
    event = deliver(mixed)
    assert isinstance(event, VideoEvent)
    assert event.video_playback_id == "signed-1"

    public_only = ready_body(playback_ids=[{"id": "public-1", "policy": "public"}])
    assert isinstance(deliver(public_only), IgnoredVideoEvent)


@pytest.mark.parametrize("duration", [None, "93", -1, float("inf"), True])
def test_an_unusable_duration_is_none(duration: object) -> None:
    body = ready_body(duration=duration).replace(b"Infinity", b"1e999")
    event = deliver(body)
    assert isinstance(event, VideoEvent)
    assert event.duration_seconds is None


@pytest.mark.parametrize(
    "body",
    [
        json.dumps({"type": "video.asset.created", "data": {"id": "asset-1"}}).encode(),
        json.dumps({"type": "video.asset.ready", "data": "not-an-object"}).encode(),
        json.dumps({"type": "video.asset.ready", "data": {"status": "ready"}}).encode(),
        json.dumps({"type": "video.upload.asset_created", "data": {"id": "upload-1"}}).encode(),
        json.dumps(["not", "an", "event"]).encode(),
        b"not json",
    ],
)
def test_events_this_platform_does_not_use_are_ignored(body: bytes) -> None:
    """Acknowledged and dropped: refusing a genuine delivery only makes Mux
    retry it for a day."""
    assert isinstance(deliver(body), IgnoredVideoEvent)


# --------------------------------------------------------------------------
# The direct upload
# --------------------------------------------------------------------------


def test_an_upload_is_created_signed_basic_and_capped_at_1080p() -> None:
    host, recorder = mux(
        lambda _: httpx.Response(
            201,
            json={"data": {"id": "upload-1", "url": "https://storage.example/u", "status": "w"}},
        )
    )

    upload = host.create_upload(cors_origin="https://app.example.test")

    assert upload == DirectUpload(
        video_upload_id="upload-1", upload_url="https://storage.example/u"
    )
    (request,) = recorder.seen
    assert request.method == "POST"
    assert str(request.url) == f"{API_BASE}/uploads"
    assert json.loads(request.content) == {
        "cors_origin": "https://app.example.test",
        "new_asset_settings": {
            "playback_policies": ["signed"],
            "video_quality": "basic",
            "max_resolution_tier": "1080p",
        },
    }
    expected = base64.b64encode(f"{TOKEN_ID}:{TOKEN_SECRET}".encode()).decode()
    assert request.headers["Authorization"] == f"Basic {expected}"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": {"messages": ["boom"]}}),
        httpx.Response(401, text=f"bad token {TOKEN_SECRET}"),
        httpx.Response(201, json={"data": {"id": "upload-1"}}),
        httpx.Response(201, json=["data"]),
        httpx.Response(201, text="not json"),
    ],
)
def test_a_failed_or_unreadable_upload_is_an_upstream_error(response: httpx.Response) -> None:
    host, _ = mux(lambda _: response)

    with pytest.raises(UpstreamError) as raised:
        host.create_upload(cors_origin="https://app.example.test")

    assert TOKEN_SECRET not in str(raised.value)


def test_an_unreachable_mux_is_an_upstream_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    host, _ = mux(refuse)
    with pytest.raises(UpstreamError):
        host.create_upload(cors_origin="https://app.example.test")


# --------------------------------------------------------------------------
# Removal
# --------------------------------------------------------------------------


def test_an_asset_is_deleted() -> None:
    host, recorder = mux(lambda _: httpx.Response(204))

    host.delete_asset("asset-1")

    (request,) = recorder.seen
    assert request.method == "DELETE"
    assert str(request.url) == f"{API_BASE}/assets/asset-1"
    assert request.headers["Authorization"].startswith("Basic ")


def test_an_asset_already_gone_counts_as_deleted() -> None:
    host, _ = mux(lambda _: httpx.Response(404))
    host.delete_asset("asset-1")


def test_an_asset_id_cannot_reach_another_path() -> None:
    host, recorder = mux(lambda _: httpx.Response(204))

    host.delete_asset("../uploads/x")

    assert recorder.seen[0].url.raw_path == b"/video/v1/assets/..%2Fuploads%2Fx"


def test_a_failed_delete_is_an_upstream_error() -> None:
    host, _ = mux(lambda _: httpx.Response(500))
    with pytest.raises(UpstreamError):
        host.delete_asset("asset-1")


# --------------------------------------------------------------------------
# The signed playback token
# --------------------------------------------------------------------------


def test_a_playback_token_verifies_with_the_public_key_and_carries_muxs_claims() -> None:
    host, _ = mux()

    token = host.playback_token("playback-1", lifetime=dt.timedelta(minutes=30))

    claims = jwt.decode(
        token,
        PUBLIC_PEM,
        algorithms=["RS256"],
        audience=PLAYBACK_AUDIENCE,
        options={"verify_exp": False},
    )
    assert claims == {
        "sub": "playback-1",
        "aud": "v",
        "exp": int(NOW) + 1800,
        "kid": KEY_ID,
    }
    assert jwt.get_unverified_header(token)["kid"] == KEY_ID
    assert jwt.get_unverified_header(token)["alg"] == "RS256"


def test_a_playback_token_lasts_an_hour_by_default() -> None:
    host, _ = mux()
    token = host.playback_token("playback-1")
    claims = jwt.decode(
        token, PUBLIC_PEM, algorithms=["RS256"], audience="v", options={"verify_exp": False}
    )
    assert dt.timedelta(hours=1) == DEFAULT_PLAYBACK_LIFETIME
    assert claims["exp"] == int(NOW) + 3600


def test_a_token_with_no_lifetime_is_refused() -> None:
    host, _ = mux()
    with pytest.raises(ValueError, match="lifetime"):
        host.playback_token("playback-1", lifetime=dt.timedelta(0))


def test_a_token_may_last_the_maximum_and_no_longer() -> None:
    """A token outliving its video's removal keeps playing it, so the lifetime
    is capped: exactly the maximum is allowed, one second more is not."""
    host, _ = mux()
    token = host.playback_token("playback-1", lifetime=MAX_PLAYBACK_LIFETIME)
    claims = jwt.decode(
        token, PUBLIC_PEM, algorithms=["RS256"], audience="v", options={"verify_exp": False}
    )
    assert claims["exp"] == int(NOW + MAX_PLAYBACK_LIFETIME.total_seconds())
    assert dt.timedelta(hours=24) == MAX_PLAYBACK_LIFETIME

    with pytest.raises(ValueError, match="lifetime"):
        host.playback_token("playback-1", lifetime=MAX_PLAYBACK_LIFETIME + dt.timedelta(seconds=1))


def test_a_signing_key_that_is_not_muxs_form_fails_without_echoing_it() -> None:
    for bad in ("not-base64-key-material", base64.b64encode(b"not a pem").decode()):
        with pytest.raises(ConfigurationError) as raised:
            MuxVideoHost(
                token_id=TOKEN_ID,
                token_secret=TOKEN_SECRET,
                webhook_secret=SECRET,
                signing_key_id=KEY_ID,
                signing_private_key=bad,
            )
        assert bad not in str(raised.value)
        assert "MUX_SIGNING_PRIVATE_KEY" in str(raised.value)


# --------------------------------------------------------------------------
# Unconfigured, and choosing the adapter
# --------------------------------------------------------------------------


def test_the_null_host_uploads_nothing_and_verifies_nothing() -> None:
    host = NullVideoHost()

    assert host.video_provider is None
    with pytest.raises(UpstreamError):
        host.create_upload(cors_origin="https://app.example.test")
    with pytest.raises(UntrustedCallbackError):
        host.verify_webhook(BODY, {"mux-signature": sign(BODY)})
    with pytest.raises(UpstreamError):
        host.delete_asset("asset-1")
    with pytest.raises(UpstreamError):
        host.playback_token("playback-1")


def settings(**values: object) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]


MUX_SETTINGS = {
    "mux_token_id": TOKEN_ID,
    "mux_token_secret": TOKEN_SECRET,
    "mux_webhook_secret": SECRET,
    "mux_signing_key_id": KEY_ID,
    "mux_signing_private_key": PRIVATE_KEY_B64,
}


def test_no_keys_means_the_null_host() -> None:
    chosen: VideoHostPort = video_host_for(settings())
    assert isinstance(chosen, NullVideoHost)
    assert not isinstance(chosen, MuxVideoHost)


def test_blank_keys_mean_the_null_host() -> None:
    blank = dict.fromkeys(MUX_SETTINGS, " ")
    assert not isinstance(video_host_for(settings(**blank)), MuxVideoHost)


def test_all_five_keys_mean_mux() -> None:
    chosen = video_host_for(settings(**MUX_SETTINGS))
    assert isinstance(chosen, MuxVideoHost)
    assert chosen.video_provider == "mux"


@pytest.mark.parametrize("missing", sorted(MUX_SETTINGS))
def test_half_a_configuration_refuses_to_start(missing: str) -> None:
    partial = {key: value for key, value in MUX_SETTINGS.items() if key != missing}
    with pytest.raises(ValidationError, match="go together"):
        settings(**partial)


# Fixed ids: the PEM is generated per process, so as an id it would differ
# between xdist workers and stop the run ("Different tests were collected").
@pytest.mark.parametrize(
    "key",
    [PRIVATE_PEM.decode(), "not base64!", base64.b64encode(b"no pem").decode()],
    ids=["raw-pem", "not-base64", "base64-without-pem"],
)
def test_a_signing_key_not_in_muxs_form_refuses_to_start(key: str) -> None:
    with pytest.raises(ValidationError, match="base64-encoded PEM") as raised:
        settings(**(MUX_SETTINGS | {"mux_signing_private_key": key}))
    assert "PRIVATE KEY" not in str(raised.value)


def test_a_malformed_key_in_muxs_form_is_not_echoed_when_refused() -> None:
    """Mux's base64 form, decoding to key material with its PEM header cut off:
    neither the base64 nor any decoded line of it may reach the error, which
    lands in the start-up log."""
    body = PRIVATE_PEM.decode().splitlines()[1:-1]
    encoded = base64.b64encode("\n".join(body).encode()).decode()

    with pytest.raises(ValidationError, match="base64-encoded PEM") as raised:
        settings(**(MUX_SETTINGS | {"mux_signing_private_key": encoded}))

    # Pydantic shortens a long input in the middle, so look for any piece of
    # it, not the whole: the start or the end alone is still the key.
    message = str(raised.value)
    pieces = [encoded[i : i + 16] for i in range(0, len(encoded) - 16, 8)]
    assert not [piece for piece in pieces if piece in message]
    assert not [line for line in body if line[:16] in message]


# --------------------------------------------------------------------------
# Passthrough: which invite an asset was uploaded for (decision 372)
# --------------------------------------------------------------------------


def test_an_upload_carries_its_passthrough_into_the_new_asset() -> None:
    host, recorder = mux(
        lambda _: httpx.Response(201, json={"data": {"id": "upload-1", "url": "https://s/u"}})
    )

    host.create_upload(cors_origin="https://app.example.test", passthrough="ty-invite:abc")

    (request,) = recorder.seen
    assert json.loads(request.content)["new_asset_settings"]["passthrough"] == "ty-invite:abc"


def test_a_passthrough_longer_than_mux_takes_is_refused_before_sending() -> None:
    host, recorder = mux()

    with pytest.raises(ValueError, match="passthrough"):
        host.create_upload(cors_origin="https://a.test", passthrough="x" * 256)
    assert recorder.seen == []


def test_a_ready_asset_names_its_passthrough() -> None:
    event = deliver(ready_body(passthrough="ty-invite:abc"))

    assert isinstance(event, VideoEvent)
    assert event.passthrough == "ty-invite:abc"
    no_label = deliver(BODY)
    assert isinstance(no_label, VideoEvent)
    assert no_label.passthrough is None


def test_an_asset_created_event_names_the_upload_s_passthrough() -> None:
    body = json.dumps(
        {
            "type": "video.upload.asset_created",
            "data": {
                "id": "upload-1",
                "asset_id": "asset-1",
                "new_asset_settings": {"passthrough": "ty-invite:abc"},
            },
        }
    ).encode()

    event = deliver(body)

    assert isinstance(event, VideoEvent)
    assert event.passthrough == "ty-invite:abc"
