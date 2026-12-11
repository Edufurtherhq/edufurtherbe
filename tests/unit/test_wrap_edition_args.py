"""`scripts/wrap_edition.py` refuses a bad argument before it opens the
database (decision 379)."""

import uuid

import pytest
from scripts import wrap_edition as script


@pytest.mark.parametrize(
    "argv",
    [
        ("create", "--key", "Bad-Key", "--kind", "platform", "--year", "2030",
         "--audience", "approved_mentor", "--design", "v2"),
        ("set-flag", "--edition", "x", "quizes=off"),
        ("set-flag", "--edition", "x", "slide_seconds=99"),
        ("status", "--edition", "x", "--to", "published"),
        ("override", "--edition", "x", "--mentor", "not-a-uuid"),
        ("override", "--edition", "x", "--mentor", str(uuid.uuid4()), "--hide", "Rating"),
    ],
)  # fmt: skip
def test_a_bad_argument_never_reaches_the_database(argv: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit):
        script.parser().parse_args(argv)
