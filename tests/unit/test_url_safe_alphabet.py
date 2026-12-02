"""The URL-safe alphabet is written once (non-negotiable 8): tokens, invite
codes and base64url keys all draw from it."""

from __future__ import annotations

import base64
import re
import string
from pathlib import Path

from app.core.config import URL_SAFE_CHARACTERS

SOURCE = Path(__file__).resolve().parents[2] / "src" / "app"


def test_it_is_exactly_the_alphabet_token_urlsafe_draws_from() -> None:
    every = (string.ascii_letters + string.digits + string.punctuation).encode()
    alphabet = set(base64.urlsafe_b64encode(bytes(range(256)) * 3).decode()) - {"="}

    allowed = {chr(c) for c in every if re.fullmatch(f"[{URL_SAFE_CHARACTERS}]", chr(c))}

    assert allowed == alphabet


#: The same characters for other rules: a Loops variable name, and the
#: frontend's handle pattern quoted in a docstring.
OTHER_RULES = {"domain/email_lines.py", "domain/slugs.py"}


def test_no_module_spells_the_alphabet_but_config() -> None:
    copies = sorted(
        rel
        for path in SOURCE.rglob("*.py")
        if (rel := path.relative_to(SOURCE).as_posix()) not in OTHER_RULES
        and path.name != "config.py"
        and "A-Za-z0-9_-" in path.read_text("utf-8")
    )
    assert copies == []
