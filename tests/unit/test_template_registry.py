"""The template registry in the docs names every message the code can send.

`docs/loops-template-variables.md` is the one reference for which Loops template
each email uses, what it asks for, and the Railway value to paste (rule 8). A
`Notification` member added without a row is an email nobody knows how to
configure, so this parses the table and fails on the gap — in either direction.
The variables column is also what the message tests build against, so the table
is the only copy of what each live template declares.
"""

from __future__ import annotations

import json
import re
from collections import Counter

from tests.unit.helpers.template_registry import DOC, live_variables, rows

from app.domain.notifications import Notification


def test_no_message_has_two_rows() -> None:
    counts = Counter(row.member for row in rows())
    assert [member for member, n in counts.items() if n > 1] == []


def test_every_message_has_exactly_one_row() -> None:
    assert sorted(row.member for row in rows()) == sorted(member.value for member in Notification)


def test_every_mapped_template_lists_its_variables() -> None:
    assert [member for member, names in live_variables().items() if not names] == []


def test_the_paste_ready_value_is_every_mapped_id_and_nothing_else() -> None:
    text = DOC.read_text(encoding="utf-8")
    value = re.search(r"^EMAIL_TEMPLATES=(\{.*\})$", text, re.MULTILINE)
    assert value is not None
    pasted = json.loads(value.group(1))

    mapped = {row.member: row.template_id for row in rows() if row.template_id != "NEEDED"}
    assert pasted == mapped
