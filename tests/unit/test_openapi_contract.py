"""Contract shapes the frontend's generated client depends on, derived from the
published spec and the code rather than listed by hand.

Each guard is here because the shape drifted once (backend DRY audit, PR 12):
the same value set inlined in several schemas, two classes publishing under one
module-qualified name, an admin card missing a field every other card sends, a
cap's refusal carrying its number only in prose, and a `429` documented
differently, or not at all, per route.
"""

from __future__ import annotations

import ast
import inspect
import json
import re
import textwrap
import types
from collections.abc import Callable, Iterator
from enum import StrEnum
from typing import Any

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from tests.api_routes import api_routes

from app.api.errors import TYPE_BY_ERROR, _app_error_response
from app.core import errors
from app.core.config import Settings
from app.core.errors import LimitReachedError, RateLimitedError
from app.domain.admin_sessions import SessionActor
from app.domain.availability import NextAvailableState
from app.domain.enums import CoverArt
from app.domain.suggestions import SuggestionStatus
from app.main import create_app

#: Vocabularies that once lived as inline enums in several schemas.
SHARED: tuple[type[StrEnum], ...] = (NextAvailableState, SessionActor, SuggestionStatus)


_COMPONENT = re.compile(r"/components/schemas/[^/]+")


def _inline_enums(node: object, path: str = "") -> Iterator[tuple[str, list[str]]]:
    """Every `enum` in the spec that is not itself a component."""
    if isinstance(node, dict):
        if "enum" in node and not _COMPONENT.fullmatch(path):
            yield path, node["enum"]
        for key, value in node.items():
            yield from _inline_enums(value, f"{path}/{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            yield from _inline_enums(value, f"{path}/{i}")


@pytest.mark.parametrize("vocabulary", SHARED, ids=lambda e: e.__name__)
def test_a_shared_vocabulary_is_one_component(
    openapi_spec: dict[str, Any], vocabulary: type[StrEnum]
) -> None:
    component = openapi_spec["components"]["schemas"][vocabulary.__name__]

    assert component["enum"] == [member.value for member in vocabulary]


def test_no_inline_enum_repeats_a_published_component(openapi_spec: dict[str, Any]) -> None:
    """A value set that has a component is referenced, never inlined again."""
    components = {
        frozenset(schema["enum"]): name
        for name, schema in openapi_spec["components"]["schemas"].items()
        if "enum" in schema
    }
    inline = list(_inline_enums(openapi_spec))
    assert components and inline, "nothing walked; this test would pass by inspecting nothing"

    repeats = [
        f"{path} repeats {components[frozenset(values)]}"
        for path, values in inline
        if frozenset(values) in components
    ]
    assert repeats == []


def test_no_component_name_is_module_qualified(openapi_spec: dict[str, Any]) -> None:
    """Two classes with one name publish as `app__api__schemas__...`, a name
    the client's generated types then carry."""
    names = list(openapi_spec["components"]["schemas"])

    assert "MentorAwardRead" in names and "AwardRead" in names
    assert [n for n in names if n.startswith("app__")] == []


def test_every_card_with_a_cover_colour_sends_its_art(openapi_spec: dict[str, Any]) -> None:
    schemas = openapi_spec["components"]["schemas"]
    with_colour = [n for n, s in schemas.items() if "cover_color" in s.get("properties", {})]
    assert "AdminMentorRowRead" in with_colour

    missing = [n for n in with_colour if "cover_art" not in schemas[n]["properties"]]
    assert missing == []
    for name in with_colour:
        art = json.dumps(schemas[name]["properties"]["cover_art"])
        assert f"#/components/schemas/{CoverArt.__name__}" in art, name


# --------------------------------------------------------------------------
# Caps
# --------------------------------------------------------------------------

#: Every cap refusal `core.errors` names, by the house spelling.
CAPS = [
    obj
    for name, obj in vars(errors).items()
    if isinstance(obj, type) and issubclass(obj, errors.AppError) and "LimitReached" in name
]


def test_caps_are_found() -> None:
    assert errors.BookingLimitReachedError in CAPS
    assert errors.PendingUploadLimitReachedError in CAPS


@pytest.mark.parametrize("cap", CAPS, ids=lambda c: c.__name__)
def test_a_cap_refusal_carries_its_limit(cap: type[errors.AppError]) -> None:
    """One extension for every cap (`LimitReachedError`): the number rides as
    `limit`, and each cap keeps its own problem type."""
    assert issubclass(cap, LimitReachedError)
    if cap is LimitReachedError:
        return
    body = json.loads(bytes(_app_error_response(cap("full", limit=7)).body))

    assert body["status"] == 409
    assert body["limit"] == 7
    assert body["type"] == TYPE_BY_ERROR[cap]


# --------------------------------------------------------------------------
# 429
# --------------------------------------------------------------------------


def _called(fn: Callable[..., Any]) -> tuple[set[Callable[..., Any]], bool]:
    """The project functions `fn` names, and whether it raises `RateLimitedError`.
    Sees only a bare `raise RateLimitedError(...)` and module-level calls by name
    or `module.func`: not `errors.RateLimitedError`, a subclass, or a limiter
    reached through a method. Enough for today's two raise sites."""
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except OSError, TypeError:
        return set(), False
    raises = any(
        isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
        and node.exc.func.id == RateLimitedError.__name__
        for node in ast.walk(tree)
    )
    scope = getattr(fn, "__globals__", {})
    found: set[Callable[..., Any]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            target = scope.get(node.id)
        elif (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and isinstance(scope.get(node.value.id), types.ModuleType)
        ):
            target = getattr(scope[node.value.id], node.attr, None)
        else:
            continue
        if isinstance(target, types.FunctionType) and target.__module__.startswith("app."):
            found.add(inspect.unwrap(target))
    return found, raises


def _can_rate_limit(fn: Callable[..., Any], seen: set[Callable[..., Any]]) -> bool:
    """`fn`, or a project function it reaches by name, raises `RateLimitedError`."""
    if fn in seen:
        return False
    seen.add(fn)
    called, raises = _called(fn)
    return raises or any(_can_rate_limit(f, seen) for f in called)


def _calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    if dependant.call is not None:
        yield inspect.unwrap(dependant.call)
    for sub in dependant.dependencies:
        yield from _calls(sub)


def _rate_limited_operations() -> list[tuple[str, str]]:
    app = create_app(Settings(_env_file=None))
    routes: list[APIRoute] = list(api_routes(app.routes))
    return [
        (method.lower(), route.path)
        for route in routes
        if any(_can_rate_limit(fn, set()) for fn in _calls(route.dependant))
        for method in route.methods
    ]


def test_rate_limited_routes_document_429(openapi_spec: dict[str, Any]) -> None:
    """Every route whose dependencies can raise `RateLimitedError` documents
    the `429`: the problem type and `Retry-After` (`errors.rate_limited`)."""
    operations = _rate_limited_operations()
    assert ("post", "/api/v1/me/intake-files") in operations
    assert ("post", "/api/v1/sessions/{session_id}/call-token") in operations

    undocumented = []
    for method, path in operations:
        documented = openapi_spec["paths"][path][method]["responses"].get("429")
        if not documented or "Retry-After" not in documented.get("headers", {}):
            undocumented.append(f"{method.upper()} {path}")
            continue
        assert documented["description"].startswith("`/problems/rate-limited`"), path
    assert undocumented == []


def test_every_documented_429_carries_retry_after(openapi_spec: dict[str, Any]) -> None:
    documented = [
        (path, operation["responses"]["429"])
        for path, operations in openapi_spec["paths"].items()
        for operation in operations.values()
        if "429" in operation.get("responses", {})
    ]
    assert documented

    assert [p for p, r in documented if "Retry-After" not in r.get("headers", {})] == []
