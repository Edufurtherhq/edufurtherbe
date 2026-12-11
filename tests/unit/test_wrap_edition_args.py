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
        ("override", "--edition", "x", "--mentor", str(uuid.uuid4()), "--hide", "rating!"),
        ("create", "--key", "k", "--kind", "platform", "--year", "2030",
         "--audience", "approved_mentor", "--design", ""),
        ("create", "--key", "k", "--kind", "platform", "--year", "10000",
         "--audience", "approved_mentor", "--design", "v2"),
    ],
)  # fmt: skip
def test_a_bad_argument_never_reaches_the_database(argv: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit):
        script.parser().parse_args(argv)


def test_a_refusal_says_the_rule_not_argparse_s_generic_words(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit):
        script.parser().parse_args(["set-flag", "--edition", "x", "quizes=off"])

    assert "no such switch: 'quizes'" in capsys.readouterr().err
