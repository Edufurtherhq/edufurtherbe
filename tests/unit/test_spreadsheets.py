"""A CSV cell a spreadsheet can never run as a formula (OWASP CSV injection)."""

import pytest

from app.domain.spreadsheets import safe_cell


@pytest.mark.parametrize(
    "text",
    ['=HYPERLINK("http://evil")', "+1+1", "-2+3", "@SUM(A1)", "\t=1", "\r=1"],
)
def test_text_a_spreadsheet_would_run_is_quoted(text: str) -> None:
    assert safe_cell(text) == "'" + text


@pytest.mark.parametrize("value", ["Goodness", "", "a=b", 42, -5, 4.5, None])
def test_everything_else_is_left_alone(value: object) -> None:
    assert safe_cell(value) == value
