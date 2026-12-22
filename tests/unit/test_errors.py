"""The error taxonomy.

Guards the property the API layer relies on: one base class it can map to a
response, so a new error type cannot escape as an unhandled 500.
"""

import ast
from pathlib import Path

import pytest

from app.api.errors import STATUS_BY_ERROR, TYPE_BY_ERROR
from app.core import errors
from app.core.errors import (
    AppError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)


def test_every_error_derives_from_app_error() -> None:
    for error_type in (NotFoundError, ConflictError, ValidationError):
        assert issubclass(error_type, AppError)


def test_app_error_is_an_exception() -> None:
    assert issubclass(AppError, Exception)


def test_errors_carry_their_message() -> None:
    error = NotFoundError("mentor not found")

    assert str(error) == "mentor not found"


ROOT = Path(__file__).resolve().parents[2]
HOME = ROOT / "src" / "app" / "core" / "errors.py"

#: Every wording `core/errors.py` holds, found rather than listed.
WORDINGS = {
    name: value for name, value in vars(errors).items() if name.isupper() and isinstance(value, str)
}


def _typed_not_found_details() -> list[tuple[str, str]]:
    """Each `...NotFoundError("<literal>")` in `src`: where, and the literal."""
    found = []
    for path in (ROOT / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and node.args):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
            detail = node.args[0]
            if (
                name.endswith("NotFoundError")
                and isinstance(detail, ast.Constant)
                and isinstance(detail.value, str)
            ):
                found.append((f"{path.relative_to(ROOT)}:{node.lineno}", detail.value))
    return found


def test_the_scan_sees_typed_not_found_details() -> None:
    """A scan that matches nothing would pass every guard below."""
    assert _typed_not_found_details()


def test_no_not_found_detail_is_typed_twice() -> None:
    """A wording raised from two places lives in `core/errors.py`."""
    seen: dict[str, list[str]] = {}
    for where, detail in _typed_not_found_details():
        seen.setdefault(detail, []).append(where)
    assert {detail: at for detail, at in seen.items() if len(at) > 1} == {}


def test_no_not_found_detail_retypes_a_shared_wording() -> None:
    shared = set(WORDINGS.values())
    assert [(where, d) for where, d in _typed_not_found_details() if d in shared] == []


def test_no_shared_wording_is_quoted_outside_its_home() -> None:
    """Scripts and tests import the constant too, so the two cannot drift."""
    copies = [
        f"{path.relative_to(ROOT)}: {name}"
        for top in ("src", "scripts", "tests")
        for path in (ROOT / top).rglob("*.py")
        if path != HOME
        for name, value in WORDINGS.items()
        if f'"{value}"' in path.read_text(encoding="utf-8")
    ]
    assert copies == []


#: Wordings folded into `NO_MENTOR_PROFILE`; neither may come back.
RETIRED_NOT_FOUND = ("you have no mentor profile", "no mentor profile for that user")


def test_retired_not_found_wordings_stay_gone() -> None:
    copies = [
        f"{path.relative_to(ROOT)}: {wording}"
        for top in ("src", "scripts", "tests")
        for path in (ROOT / top).rglob("*.py")
        if path != Path(__file__).resolve()
        for wording in RETIRED_NOT_FOUND
        if f'"{wording}"' in path.read_text(encoding="utf-8")
    ]
    assert copies == []


@pytest.mark.parametrize("name", sorted(WORDINGS))
def test_the_home_defines_each_wording_once(name: str) -> None:
    assert HOME.read_text(encoding="utf-8").count(f'"{WORDINGS[name]}"') == 1


def _subclasses(base: type) -> set[type]:
    direct = set(base.__subclasses__())
    return direct.union(*(_subclasses(sub) for sub in direct))


#: Every 503, found from the base rather than listed.
UNAVAILABLE = _subclasses(ServiceUnavailableError)


def test_the_503_base_is_the_only_503_mapping() -> None:
    assert UNAVAILABLE
    assert [e for e, code in STATUS_BY_ERROR.items() if code == 503] == [ServiceUnavailableError]


@pytest.mark.parametrize("error_type", sorted(UNAVAILABLE, key=lambda e: e.__name__))
def test_each_unavailable_error_has_its_own_problem_type(error_type: type) -> None:
    assert error_type in TYPE_BY_ERROR
    others = {TYPE_BY_ERROR[e] for e in UNAVAILABLE if e is not error_type and e in TYPE_BY_ERROR}
    assert TYPE_BY_ERROR[error_type] not in others


def test_the_503_base_has_no_problem_type_of_its_own() -> None:
    assert ServiceUnavailableError not in TYPE_BY_ERROR
