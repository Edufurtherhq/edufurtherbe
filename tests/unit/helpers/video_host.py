"""What `test_video_host.py` shares with other test modules."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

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
