"""The Emailit audiences adapter, asserted on the requests it sends.

Every route is answered by a script keyed on ``(method, path)``, so a test names
exactly what Emailit says and then checks what the adapter asked for: that is
where a resubscribe would show, as a body field or a call that should not exist.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.core.errors import UpstreamError
from app.infra.clients.emailit import EmailitApi
from app.infra.clients.emailit_audiences import (
    AudienceContact,
    AudienceOutcome,
    EmailitAudiences,
    EmailitError,
    NullAudiences,
    OptOutRestoreFailedError,
    audiences_for,
)

BASE = "https://api.emailit.com/v2"
KEY = "secret_test-emailit-key"
AUDIENCE = "aud_thanks"
EMAIL = "goodness@example.test"
ENCODED = "goodness%40example.test"

Reply = httpx.Response | Callable[[httpx.Request], httpx.Response]


def emailit(
    replies: dict[tuple[str, str], Reply],
    seen: list[httpx.Request],
    pauses: list[float] | None = None,
) -> EmailitAudiences:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        reply = replies.get((request.method, request.url.raw_path.decode()))
        if reply is None:
            return httpx.Response(599, json={"error": "unscripted"})
        return reply(request) if callable(reply) else reply

    return EmailitAudiences(
        EmailitApi(KEY, BASE, httpx.Client(transport=httpx.MockTransport(handle))),
        sleep=(pauses if pauses is not None else []).append,
    )


def body(request: httpx.Request) -> dict[str, object]:
    parsed = json.loads(request.content)
    assert isinstance(parsed, dict)
    return parsed


def contact(**overrides: object) -> dict[str, object]:
    found: dict[str, object] = {
        "object": "contact",
        "id": "con_1",
        "email": EMAIL,
        "custom_fields": {},
        "unsubscribed": False,
        "audiences": [],
    }
    return found | overrides


def subscriber(*, subscribed: bool) -> dict[str, object]:
    return {"object": "subscriber", "id": "sub_1", "email": EMAIL, "subscribed": subscribed}


THANKS = AudienceContact(
    email="Goodness@Example.TEST",
    first_name="Goodness",
    last_name="Ade",
    custom_fields={
        "mentor_first_name": "Ibrahim",
        "upload_link": "https://upload.example.test/abc",
        "campaign": "ty-2026",
    },
)

#: Fields that change marketing or subscription status, on any endpoint.
SUBSCRIPTION_FIELDS = {"unsubscribed", "subscribed", "audiences", "double_opt_in"}


# --- upsert ----------------------------------------------------------------


def test_a_new_contact_is_created_lower_cased_with_its_fields_and_nothing_else() -> None:
    seen: list[httpx.Request] = []
    client = emailit({("POST", "/v2/contacts"): httpx.Response(201, json=contact())}, seen)

    client.upsert_contact(THANKS)

    [request] = seen
    assert str(request.url) == f"{BASE}/contacts"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert body(request) == {
        "email": EMAIL,
        "first_name": "Goodness",
        "last_name": "Ade",
        "custom_fields": dict(THANKS.custom_fields),
    }


def test_an_existing_contact_is_updated_keeping_its_other_fields_and_its_status() -> None:
    """Emailit's update *replaces* custom fields, so the ones the contact already
    has are carried, and ours win where both name a key."""
    seen: list[httpx.Request] = []
    existing = contact(custom_fields={"country": "NG", "campaign": "old"}, unsubscribed=True)
    client = emailit(
        {
            ("POST", "/v2/contacts"): httpx.Response(
                409, json={"error": "Contact with this email already exists", "existing": existing}
            ),
            ("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json=existing),
        },
        seen,
    )

    client.upsert_contact(THANKS)

    create, update = seen
    assert update.url.raw_path.decode() == f"/v2/contacts/{ENCODED}"
    assert body(update) == {
        "first_name": "Goodness",
        "last_name": "Ade",
        "custom_fields": {"country": "NG", **THANKS.custom_fields},
    }
    assert SUBSCRIPTION_FIELDS.isdisjoint(body(create)) and SUBSCRIPTION_FIELDS.isdisjoint(
        body(update)
    )


def test_a_conflict_without_the_existing_contact_reads_it_before_updating() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {
            ("POST", "/v2/contacts"): httpx.Response(409, json={"error": "exists"}),
            ("GET", f"/v2/contacts/{ENCODED}"): httpx.Response(
                200, json=contact(custom_fields={"country": "GH"})
            ),
            ("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json=contact()),
        },
        seen,
    )

    client.upsert_contact(THANKS)

    assert [r.method for r in seen] == ["POST", "GET", "POST"]
    assert body(seen[2])["custom_fields"] == {"country": "GH", **THANKS.custom_fields}


# --- audiences -------------------------------------------------------------


def adding(
    *, contact_reply: httpx.Response, subscriber_reply: httpx.Response, add_status: int = 201
) -> dict[tuple[str, str], Reply]:
    return {
        ("GET", f"/v2/contacts/{ENCODED}"): contact_reply,
        ("GET", f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}"): subscriber_reply,
        ("POST", f"/v2/audiences/{AUDIENCE}/subscribers"): httpx.Response(
            add_status, json=subscriber(subscribed=True)
        ),
    }


NOT_FOUND = httpx.Response(404, json={"error": "not found"})


def test_a_contact_not_yet_in_the_audience_is_added_by_email_alone() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        adding(contact_reply=httpx.Response(200, json=contact()), subscriber_reply=NOT_FOUND),
        seen,
    )

    outcome = client.add_to_audience("GOODNESS@example.test", AUDIENCE)

    assert outcome is AudienceOutcome.ADDED
    add = seen[-1]
    assert (add.method, add.url.raw_path.decode()) == (
        "POST",
        f"/v2/audiences/{AUDIENCE}/subscribers",
    )
    # Names or fields here would overwrite the contact's; opt-in flags would
    # change how they are subscribed. Only the address goes.
    assert body(add) == {"email": EMAIL}


def test_an_absent_contact_is_added() -> None:
    seen: list[httpx.Request] = []
    client = emailit(adding(contact_reply=NOT_FOUND, subscriber_reply=NOT_FOUND), seen)

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.ADDED
    assert seen[-1].method == "POST"


def test_a_subscriber_who_unsubscribed_from_the_audience_is_skipped() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        adding(
            contact_reply=httpx.Response(200, json=contact()),
            subscriber_reply=httpx.Response(200, json=subscriber(subscribed=False)),
        ),
        seen,
    )

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.SKIPPED_UNSUBSCRIBED
    assert all(r.method == "GET" for r in seen)


def test_a_contact_unsubscribed_from_all_marketing_is_skipped() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        adding(
            contact_reply=httpx.Response(200, json=contact(unsubscribed=True)),
            subscriber_reply=NOT_FOUND,
        ),
        seen,
    )

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.SKIPPED_UNSUBSCRIBED
    assert all(r.method == "GET" for r in seen)


def test_a_current_subscriber_is_left_as_is() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        adding(
            contact_reply=httpx.Response(200, json=contact()),
            subscriber_reply=httpx.Response(200, json=subscriber(subscribed=True)),
        ),
        seen,
    )

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.ALREADY_SUBSCRIBED
    assert all(r.method == "GET" for r in seen)


def test_a_conflict_on_add_is_already_subscribed() -> None:
    client = emailit(
        adding(
            contact_reply=httpx.Response(200, json=contact()),
            subscriber_reply=NOT_FOUND,
            add_status=409,
        ),
        [],
    )

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.ALREADY_SUBSCRIBED


def test_an_opt_out_that_lands_between_the_check_and_the_add_is_restored(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Emailit answers 200 when the add *resubscribed* someone. That can only be
    an opt-out made after our check, so it is put back at once."""
    seen: list[httpx.Request] = []
    replies = adding(
        contact_reply=httpx.Response(200, json=contact()),
        subscriber_reply=NOT_FOUND,
        add_status=200,
    )
    replies[("POST", f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}")] = httpx.Response(
        200, json=subscriber(subscribed=False)
    )
    client = emailit(replies, seen)

    with caplog.at_level(logging.WARNING):
        outcome = client.add_to_audience(EMAIL, AUDIENCE)

    assert outcome is AudienceOutcome.SKIPPED_UNSUBSCRIBED
    restore = seen[-1]
    assert restore.url.raw_path.decode() == f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}"
    assert body(restore) == {"subscribed": False}
    assert caplog.records and EMAIL not in caplog.text


RESTORE = ("POST", f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}")


def resubscribed(restore: Reply) -> dict[tuple[str, str], Reply]:
    """The add answers 200, as when someone opted out after our check."""
    replies = adding(
        contact_reply=httpx.Response(200, json=contact()),
        subscriber_reply=NOT_FOUND,
        add_status=200,
    )
    replies[RESTORE] = restore
    return replies


def answering_in_turn(*replies: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    queue = list(replies)
    return lambda _request: queue.pop(0) if len(queue) > 1 else queue[0]


def test_a_restore_that_fails_once_is_retried_until_it_lands() -> None:
    seen: list[httpx.Request] = []
    pauses: list[float] = []
    restore = answering_in_turn(
        httpx.Response(503, json={}), httpx.Response(200, json=subscriber(subscribed=False))
    )
    client = emailit(resubscribed(restore), seen, pauses)

    assert client.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.SKIPPED_UNSUBSCRIBED

    restores = [r for r in seen if (r.method, r.url.raw_path.decode()) == RESTORE]
    assert len(restores) == 2 and all(body(r) == {"subscribed": False} for r in restores)
    assert len(pauses) == 1


@pytest.mark.parametrize("failure", ["429", "500", "timeout"])
def test_a_restore_that_never_lands_raises_for_a_person_to_fix_it(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    def restore(request: httpx.Request) -> httpx.Response:
        if failure == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(int(failure), json={})

    seen: list[httpx.Request] = []
    client = emailit(resubscribed(restore), seen)

    with caplog.at_level(logging.WARNING), pytest.raises(OptOutRestoreFailedError) as raised:
        client.add_to_audience(EMAIL, AUDIENCE)

    assert isinstance(raised.value, EmailitError)
    assert "by hand" in str(raised.value) and AUDIENCE in str(raised.value)
    assert EMAIL not in str(raised.value) and EMAIL not in caplog.text
    assert KEY not in str(raised.value) and KEY not in caplog.text
    assert len([r for r in seen if (r.method, r.url.raw_path.decode()) == RESTORE]) == 3
    ours = [r for r in caplog.records if r.name.endswith("emailit_audiences")]
    assert len(ours) == 5  # the resubscribe, three failed tries, the give-up
    assert all(getattr(r, "audience_id", None) == AUDIENCE for r in ours)


def test_an_address_is_encoded_whole_in_the_path() -> None:
    """``+`` and ``/`` are legal in an address; unencoded, ``/`` opens a new path
    segment and ``+`` can arrive as a space."""
    seen: list[httpx.Request] = []
    client = emailit({}, seen)

    with pytest.raises(EmailitError):
        client.add_tags("a+b/c@example.test", ["x"])

    assert seen[0].url.raw_path.decode() == "/v2/contacts/a%2Bb%2Fc%40example.test/tags"


# --- delete ----------------------------------------------------------------


def test_a_contact_is_deleted_by_email() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {("DELETE", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json={"deleted": True})},
        seen,
    )

    client.delete_contact("Goodness@Example.test")

    [request] = seen
    assert request.method == "DELETE" and request.content == b""


def test_a_contact_already_gone_is_deleted() -> None:
    client = emailit({("DELETE", f"/v2/contacts/{ENCODED}"): NOT_FOUND}, [])

    client.delete_contact(EMAIL)


def test_a_refused_delete_raises() -> None:
    client = emailit({("DELETE", f"/v2/contacts/{ENCODED}"): httpx.Response(500, json={})}, [])

    with pytest.raises(EmailitError, match="500"):
        client.delete_contact(EMAIL)


# --- tags ------------------------------------------------------------------


def test_tags_are_added_to_the_contact_by_email() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {("POST", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(200, json={"data": {}})}, seen
    )

    client.add_tags(" Goodness@Example.test ", ["ty-mentor-goodness", "video-received"])

    [request] = seen
    assert body(request) == {"tags": ["ty-mentor-goodness", "video-received"]}


TAGS = f"/v2/contacts/{ENCODED}/tags"
CONTACT = f"/v2/contacts/{ENCODED}"


@pytest.mark.parametrize("removed", [200, 404])
def test_a_retag_removes_the_tag_then_adds_it_so_the_automation_starts(removed: int) -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {
            ("GET", CONTACT): httpx.Response(200, json=contact()),
            ("DELETE", TAGS): httpx.Response(removed, json={}),
            ("POST", TAGS): httpx.Response(200, json={"data": {}}),
        },
        seen,
    )

    outcome = client.retag(" Goodness@Example.test ", "ty-remind-thank-you-2026")

    assert outcome is AudienceOutcome.ADDED
    assert [(r.method, r.url.raw_path.decode()) for r in seen] == [
        ("GET", CONTACT),
        ("DELETE", TAGS),
        ("POST", TAGS),
    ]
    assert body(seen[1]) == body(seen[2]) == {"tags": ["ty-remind-thank-you-2026"]}


def test_a_retag_skips_an_opted_out_contact_untouched() -> None:
    seen: list[httpx.Request] = []
    client = emailit({("GET", CONTACT): httpx.Response(200, json=contact(unsubscribed=True))}, seen)

    assert client.retag(EMAIL, "ty-remind-x") is AudienceOutcome.SKIPPED_UNSUBSCRIBED
    assert [r.method for r in seen] == ["GET"]


@pytest.mark.parametrize("failing", [("GET", CONTACT), ("POST", TAGS)])
def test_a_retag_raises_for_a_missing_contact_or_a_refused_add(failing: tuple[str, str]) -> None:
    replies: dict[tuple[str, str], Reply] = {
        ("GET", CONTACT): httpx.Response(200, json=contact()),
        ("DELETE", TAGS): httpx.Response(200, json={}),
        ("POST", TAGS): httpx.Response(200, json={}),
    }
    replies[failing] = httpx.Response(404 if failing[0] == "GET" else 500, json={})

    with pytest.raises(EmailitError):
        emailit(replies, []).retag(EMAIL, "ty-remind-x")


# --- failures --------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 401, 404, 422, 429, 500, 503])
def test_a_refusal_raises_the_typed_error_naming_the_status_only(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    client = emailit(
        {
            ("POST", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(
                status, json={"error": f"bad {EMAIL} {KEY}"}
            )
        },
        [],
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(EmailitError) as raised:
        client.add_tags(EMAIL, ["video-received"])

    assert isinstance(raised.value, UpstreamError)
    assert str(status) in str(raised.value)
    for secret in (KEY, EMAIL):
        assert secret not in str(raised.value) and secret not in caplog.text
    assert raised.value.__cause__ is None


def test_a_create_refusal_other_than_conflict_raises() -> None:
    client = emailit({("POST", "/v2/contacts"): httpx.Response(422, json={"usage": {}})}, [])

    with pytest.raises(EmailitError, match="422"):
        client.upsert_contact(THANKS)


def test_a_subscriber_lookup_failure_raises_rather_than_adding() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        adding(
            contact_reply=httpx.Response(200, json=contact()),
            subscriber_reply=httpx.Response(500, json={}),
        ),
        seen,
    )

    with pytest.raises(EmailitError):
        client.add_to_audience(EMAIL, AUDIENCE)
    assert all(r.method == "GET" for r in seen)


def test_an_unreachable_provider_raises_without_the_key_or_the_request() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"timed out {request.headers}", request=request)

    client = EmailitAudiences(
        EmailitApi(KEY, BASE, httpx.Client(transport=httpx.MockTransport(refuse)))
    )

    with pytest.raises(EmailitError) as raised:
        client.add_tags(EMAIL, ["x"])

    assert "ConnectTimeout" in str(raised.value)
    assert KEY not in str(raised.value) and raised.value.__cause__ is None
    assert KEY not in repr(client)


# --- wiring ----------------------------------------------------------------


def test_no_key_means_the_null_adapter_which_sends_nothing() -> None:
    chosen = audiences_for(Settings(_env_file=None, emailit_api_key=None))

    assert isinstance(chosen, NullAudiences)
    chosen.upsert_contact(THANKS)
    chosen.add_tags(EMAIL, ["x"])
    chosen.delete_contact(EMAIL)
    assert chosen.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.NOT_CONFIGURED
    assert chosen.retag(EMAIL, "x") is AudienceOutcome.NOT_CONFIGURED
    assert chosen.configured is False


def test_a_key_means_emailit_at_the_configured_base() -> None:
    settings = Settings(
        _env_file=None,
        emailit_api_key=SecretStr(KEY),
        emailit_api_base="https://eu.emailit.test/v2/",
    )

    chosen = audiences_for(settings)

    assert isinstance(chosen, EmailitAudiences)
    assert chosen.base == "https://eu.emailit.test/v2"
    assert chosen.configured is True


def test_the_base_defaults_to_emailit_v2_and_blank_is_unset() -> None:
    assert Settings(_env_file=None).emailit_api_base == BASE
    blank = Settings(_env_file=None, emailit_api_key=SecretStr(KEY), emailit_api_base=" ")
    chosen = audiences_for(blank)
    assert isinstance(chosen, EmailitAudiences) and chosen.base == BASE


def test_a_base_without_a_web_scheme_is_refused_at_start_up() -> None:
    with pytest.raises(ValueError, match="EMAILIT_API_BASE"):
        Settings(_env_file=None, emailit_api_base="api.emailit.com/v2")
