"""A delivery signed as QStash signs one, for every suite that fires a callback."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib

import jwt

BASE = "https://api.example.test"

SIGNING_KEY = "not-a-real-signing-key-for-local-tests"


def qstash_headers(body: bytes, *, path: str, key: str = SIGNING_KEY) -> dict[str, str]:
    """QStash's signature over ``body`` for a delivery to ``path``."""
    now = dt.datetime.now(dt.UTC)
    token = jwt.encode(
        {
            "iss": "Upstash",
            "sub": f"{BASE}{path}",
            "exp": int((now + dt.timedelta(minutes=5)).timestamp()),
            "nbf": int(now.timestamp()),
            "body": base64.urlsafe_b64encode(hashlib.sha256(body).digest()).decode(),
        },
        key,
        algorithm="HS256",
    )
    return {"Upstash-Signature": token, "Content-Type": "application/json"}
