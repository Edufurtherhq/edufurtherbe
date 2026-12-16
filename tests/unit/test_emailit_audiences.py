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
from app.domain.member_sync import ObservedContact, ObservedSubscriber
from app.infra.clients.emailit import EmailitApi
from app.infra.clients.emailit_audiences import (
    AudienceContact,
    AudienceOutcome,
    EmailitAudiences,
    EmailitError,
    NullAudiences,
    OptOutRestoreFailedError,
    TriggerUnknownError,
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


def test_marketing_is_turned_off_by_email() -> None:
    """Decision 381: the workspace-wide marketing status, not an audience."""
    seen: list[httpx.Request] = []
    client = emailit({("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json={})}, seen)

    stopped = client.stop_marketing("Goodness@Example.test")

    [request] = seen
    assert stopped is True
    assert json.loads(request.content) == {"unsubscribed": True}


def test_marketing_is_turned_back_on_by_email() -> None:
    """Decision 382: a resubscribe the person made sets the same status back."""
    seen: list[httpx.Request] = []
    client = emailit({("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json={})}, seen)

    resumed = client.resume_marketing("Goodness@Example.test")

    [request] = seen
    assert resumed is True
    assert json.loads(request.content) == {"unsubscribed": False}


MARKETING = ["stop_marketing", "resume_marketing"]


@pytest.mark.parametrize("operation", MARKETING)
@pytest.mark.parametrize("status", [404, 400, 409, 422])
def test_an_answer_retrying_cannot_change_sets_nothing_and_raises_nothing(
    status: int, operation: str
) -> None:
    """So one address never holds back the rest of a delivery."""
    client = emailit({("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(status, json={})}, [])

    assert getattr(client, operation)(EMAIL) is False


@pytest.mark.parametrize("operation", MARKETING)
@pytest.mark.parametrize("status", [401, 403, 429, 500])
def test_a_failure_that_may_pass_raises_so_the_delivery_is_retried(
    status: int, operation: str
) -> None:
    client = emailit(
        {("POST", f"/v2/contacts/{ENCODED}"): httpx.Response(status, json={})},
        [],
    )

    with pytest.raises(EmailitError, match=str(status)):
        getattr(client, operation)(EMAIL)


# --- tags ------------------------------------------------------------------


def test_tags_are_added_to_the_contact_by_email() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {("POST", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(200, json={"data": {}})}, seen
    )

    client.add_tags(" Goodness@Example.test ", ["ty-mentor-goodness", "video-received"])

    [request] = seen
    assert body(request) == {"tags": ["ty-mentor-goodness", "video-received"]}


def test_tagging_a_contact_reads_it_then_adds_the_tags() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {
            ("GET", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json=contact()),
            ("POST", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(200, json={"data": {}}),
        },
        seen,
    )

    outcome = client.tag_contact(" Goodness@Example.test ", ["video-received"])

    assert outcome is AudienceOutcome.ADDED
    assert [r.method for r in seen] == ["GET", "POST"]
    assert body(seen[1]) == {"tags": ["video-received"]}


def test_tagging_a_contact_emailit_does_not_hold_is_no_contact_and_adds_nothing() -> None:
    """The outbox reads `NO_CONTACT` as final (decision 372)."""
    seen: list[httpx.Request] = []
    client = emailit({("GET", f"/v2/contacts/{ENCODED}"): NOT_FOUND}, seen)

    assert client.tag_contact(EMAIL, ["video-received"]) is AudienceOutcome.NO_CONTACT
    assert [r.method for r in seen] == ["GET"]


def test_a_refused_tag_on_a_held_contact_raises() -> None:
    client = emailit(
        {
            ("GET", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json=contact()),
            ("POST", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(500, json={}),
        },
        [],
    )

    with pytest.raises(EmailitError, match="500"):
        client.tag_contact(EMAIL, ["video-received"])


def test_tagging_with_no_provider_is_not_configured() -> None:
    assert NullAudiences().tag_contact(EMAIL, ["x"]) is AudienceOutcome.NOT_CONFIGURED
    assert NullAudiences().untag_contact(EMAIL, ["x"]) is AudienceOutcome.NOT_CONFIGURED


def test_marketing_with_no_provider_changes_nothing() -> None:
    assert NullAudiences().stop_marketing(EMAIL) is False
    assert NullAudiences().resume_marketing(EMAIL) is False


def test_untagging_a_contact_reads_it_then_removes_the_tags() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {
            ("GET", f"/v2/contacts/{ENCODED}"): httpx.Response(200, json=contact()),
            ("DELETE", f"/v2/contacts/{ENCODED}/tags"): httpx.Response(200, json={}),
        },
        seen,
    )

    outcome = client.untag_contact(" Goodness@Example.test ", ["video-approved"])

    assert outcome is AudienceOutcome.REMOVED
    assert [r.method for r in seen] == ["GET", "DELETE"]
    assert body(seen[1]) == {"tags": ["video-approved"]}


def test_untagging_a_contact_emailit_does_not_hold_is_no_contact_and_sends_nothing() -> None:
    """The same final outcome as adding (decision 372)."""
    seen: list[httpx.Request] = []
    client = emailit({("GET", f"/v2/contacts/{ENCODED}"): NOT_FOUND}, seen)

    assert client.untag_contact(EMAIL, ["video-approved"]) is AudienceOutcome.NO_CONTACT
    assert [r.method for r in seen] == ["GET"]


TAGS = f"/v2/contacts/{ENCODED}/tags"
CONTACT = f"/v2/contacts/{ENCODED}"
MEMBER = f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}"


def retagging(**overrides: Reply) -> dict[tuple[str, str], Reply]:
    """A subscribed contact whose tag calls all succeed, unless overridden."""
    replies: dict[tuple[str, str], Reply] = {
        ("GET", CONTACT): httpx.Response(200, json=contact()),
        ("GET", MEMBER): httpx.Response(200, json=subscriber(subscribed=True)),
        ("DELETE", TAGS): httpx.Response(200, json={}),
        ("POST", TAGS): httpx.Response(200, json={"data": {}}),
    }
    keys = {"contact": ("GET", CONTACT), "member": ("GET", MEMBER)}
    keys |= {"delete": ("DELETE", TAGS), "post": ("POST", TAGS)}
    for name, reply in overrides.items():
        replies[keys[name]] = reply
    return replies


@pytest.mark.parametrize("removed", [200, 404])
def test_a_retag_removes_the_tag_then_adds_it_so_the_automation_starts(removed: int) -> None:
    seen: list[httpx.Request] = []
    client = emailit(retagging(delete=httpx.Response(removed, json={})), seen)

    outcome = client.retag(" Goodness@Example.test ", "ty-remind-thank-you-2026", AUDIENCE)

    assert outcome is AudienceOutcome.ADDED
    assert [(r.method, r.url.raw_path.decode()) for r in seen] == [
        ("GET", CONTACT),
        ("GET", MEMBER),
        ("DELETE", TAGS),
        ("POST", TAGS),
    ]
    assert body(seen[2]) == body(seen[3]) == {"tags": ["ty-remind-thank-you-2026"]}


@pytest.mark.parametrize(
    "overrides",
    [
        {"contact": httpx.Response(200, json=contact(unsubscribed=True))},
        {"member": httpx.Response(200, json=subscriber(subscribed=False))},
    ],
    ids=["all-marketing", "the-audience"],
)
def test_a_retag_skips_a_contact_opted_out_of_marketing_or_the_audience(
    overrides: dict[str, Reply],
) -> None:
    seen: list[httpx.Request] = []
    client = emailit(retagging(**overrides), seen)

    assert client.retag(EMAIL, "ty-remind-x", AUDIENCE) is AudienceOutcome.SKIPPED_UNSUBSCRIBED
    assert all(r.method == "GET" for r in seen)


@pytest.mark.parametrize("missing", ["contact", "member"])
def test_a_retag_of_a_contact_absent_from_emailit_or_the_audience_sends_nothing(
    missing: str,
) -> None:
    seen: list[httpx.Request] = []
    client = emailit(retagging(**{missing: NOT_FOUND}), seen)

    assert client.retag(EMAIL, "ty-remind-x", AUDIENCE) is AudienceOutcome.NO_CONTACT
    assert all(r.method == "GET" for r in seen)


@pytest.mark.parametrize("failing", ["contact", "member", "delete"])
def test_a_retag_failing_before_the_add_raises_an_emailit_error(failing: str) -> None:
    client = emailit(retagging(**{failing: httpx.Response(500, json={})}), [])

    with pytest.raises(EmailitError):
        client.retag(EMAIL, "ty-remind-x", AUDIENCE)


def test_a_retag_whose_final_add_fails_is_unknown_not_failed() -> None:
    """Emailit may have applied the tag before the error: the automation may
    have started, so the caller must not treat it as unsent."""
    client = emailit(retagging(post=httpx.Response(500, json={})), [])

    with pytest.raises(TriggerUnknownError) as raised:
        client.retag(EMAIL, "ty-remind-x", AUDIENCE)

    assert not isinstance(raised.value, UpstreamError)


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
    chosen.remove_tags(EMAIL, ["x"])
    assert chosen.add_to_audience(EMAIL, AUDIENCE) is AudienceOutcome.NOT_CONFIGURED
    assert chosen.retag(EMAIL, "x", AUDIENCE) is AudienceOutcome.NOT_CONFIGURED
    assert chosen.configured is False
    assert chosen.remove_from_audience(EMAIL, AUDIENCE) is False
    assert chosen.standing(EMAIL, AUDIENCE) is None
    assert list(chosen.subscribers(AUDIENCE)) == []


def test_a_key_means_emailit_at_the_configured_base() -> None:
    # Production: elsewhere it is wrapped (`test_shared_platforms`).
    settings = Settings(
        _env_file=None,
        environment="production",
        emailit_api_key=SecretStr(KEY),
        emailit_api_base="https://eu.emailit.test/v2/",
    )

    chosen = audiences_for(settings)

    assert isinstance(chosen, EmailitAudiences)
    assert chosen.base == "https://eu.emailit.test/v2"
    assert chosen.configured is True


def test_the_base_defaults_to_emailit_v2_and_blank_is_unset() -> None:
    assert Settings(_env_file=None).emailit_api_base == BASE
    blank = Settings(
        _env_file=None,
        environment="production",
        emailit_api_key=SecretStr(KEY),
        emailit_api_base=" ",
    )
    chosen = audiences_for(blank)
    assert isinstance(chosen, EmailitAudiences) and chosen.base == BASE


def test_a_base_without_a_web_scheme_is_refused_at_start_up() -> None:
    with pytest.raises(ValueError, match="EMAILIT_API_BASE"):
        Settings(_env_file=None, emailit_api_base="api.emailit.com/v2")


# --------------------------------------------------------------------------
# Leaving an audience, untagging and listing (decision 377)
# --------------------------------------------------------------------------

SUBSCRIBER_PATH = f"/v2/audiences/{AUDIENCE}/subscribers/{ENCODED}"


def test_leaving_an_audience_deletes_a_subscribed_membership() -> None:
    seen: list[httpx.Request] = []
    client = emailit(
        {
            ("GET", SUBSCRIBER_PATH): httpx.Response(200, json=subscriber(subscribed=True)),
            ("DELETE", SUBSCRIBER_PATH): httpx.Response(200, json={"deleted": True}),
        },
        seen,
    )

    assert client.remove_from_audience("Goodness@Example.TEST", AUDIENCE) is True
    assert [r.method for r in seen] == ["GET", "DELETE"]


def test_leaving_an_audience_keeps_an_unsubscribed_membership() -> None:
    """The unsubscribed record is the opt-out: deleted, a later add would
    subscribe them again."""
    seen: list[httpx.Request] = []
    client = emailit(
        {("GET", SUBSCRIBER_PATH): httpx.Response(200, json=subscriber(subscribed=False))}, seen
    )

    assert client.remove_from_audience(EMAIL, AUDIENCE) is False
    assert [r.method for r in seen] == ["GET"]


def test_leaving_an_audience_one_is_not_in_does_nothing() -> None:
    seen: list[httpx.Request] = []
    client = emailit({("GET", SUBSCRIBER_PATH): httpx.Response(404, json={})}, seen)

    assert client.remove_from_audience(EMAIL, AUDIENCE) is False
    assert [r.method for r in seen] == ["GET"]


def test_a_refused_removal_raises() -> None:
    client = emailit(
        {
            ("GET", SUBSCRIBER_PATH): httpx.Response(200, json=subscriber(subscribed=True)),
            ("DELETE", SUBSCRIBER_PATH): httpx.Response(500, json={}),
        },
        [],
    )

    with pytest.raises(EmailitError, match="500"):
        client.remove_from_audience(EMAIL, AUDIENCE)


@pytest.mark.parametrize(
    ("contact_reply", "subscriber_reply", "expected"),
    [
        (
            httpx.Response(200, json=contact()),
            httpx.Response(200, json=subscriber(subscribed=True)),
            AudienceOutcome.ALREADY_SUBSCRIBED,
        ),
        (
            httpx.Response(200, json=contact()),
            httpx.Response(200, json=subscriber(subscribed=False)),
            AudienceOutcome.SKIPPED_UNSUBSCRIBED,
        ),
        (
            httpx.Response(200, json=contact(unsubscribed=True)),
            NOT_FOUND,
            AudienceOutcome.SKIPPED_UNSUBSCRIBED,
        ),
        (httpx.Response(200, json=contact()), NOT_FOUND, None),
        (NOT_FOUND, NOT_FOUND, None),
    ],
    ids=["subscribed", "opted-out-of-audience", "opted-out-of-all", "not-a-member", "no-contact"],
)
def test_a_standing_is_the_same_opt_out_rule_as_adding(
    contact_reply: httpx.Response,
    subscriber_reply: httpx.Response,
    expected: AudienceOutcome | None,
) -> None:
    seen: list[httpx.Request] = []
    client = emailit(adding(contact_reply=contact_reply, subscriber_reply=subscriber_reply), seen)

    assert client.standing("Goodness@Example.TEST", AUDIENCE) is expected
    assert all(r.method == "GET" for r in seen)


def test_tags_are_removed_by_name() -> None:
    seen: list[httpx.Request] = []
    path = f"/v2/contacts/{ENCODED}/tags"
    client = emailit({("DELETE", path): httpx.Response(200, json={})}, seen)

    client.remove_tags(EMAIL, ["role-mentor"])

    assert [(r.method, r.url.raw_path.decode()) for r in seen] == [("DELETE", path)]
    assert body(seen[0]) == {"tags": ["role-mentor"]}


def listed(*items: dict[str, object], next_page: str | None = None) -> httpx.Response:
    return httpx.Response(200, json={"data": list(items), "next_page_url": next_page})


def test_an_audience_is_listed_page_by_page() -> None:
    seen: list[httpx.Request] = []
    pages = f"/v2/audiences/{AUDIENCE}/subscribers?page="
    first = {
        "email": "Goodness@Example.TEST",
        "subscribed": True,
        "first_name": "Goodness",
        "last_name": "",
        "custom_fields": {"role": "mentee"},
    }
    second = {"email": "b@example.test", "subscribed": False, "custom_fields": None}
    client = emailit(
        {
            ("GET", f"{pages}1&limit=100"): listed(first, next_page="/v2/next"),
            ("GET", f"{pages}2&limit=100"): listed(second),
        },
        seen,
    )

    found = list(client.subscribers(AUDIENCE))

    assert [email for email, _ in found] == [EMAIL, "b@example.test"]
    assert found[0][1] == ObservedSubscriber(AUDIENCE, True, "Goodness", None, "mentee")
    assert found[1][1] == ObservedSubscriber(AUDIENCE, False, None, None, None)
    assert len(seen) == 2


def test_contacts_are_listed_page_by_page() -> None:
    """The role and tags live on the contact: the subscriber list sends its
    custom fields empty (production, 2026-12-16), so `listed_contacts` reads them."""
    seen: list[httpx.Request] = []
    pages = "/v2/contacts?page="
    first = {
        "email": "Goodness@Example.TEST",
        "custom_fields": {"role": "mentee"},
        "tags": ["role-mentee", {"name": "onboarding-started"}, "", 7],
    }
    second = {"email": "b@example.test", "custom_fields": None}
    third = {"email": "c@example.test", "custom_fields": {"role": ""}}
    client = emailit(
        {
            ("GET", f"{pages}1&limit=100"): listed(first, next_page="/v2/next"),
            ("GET", f"{pages}2&limit=100"): listed(second, third),
        },
        seen,
    )

    found = list(client.listed_contacts())

    assert found == [
        (EMAIL, ObservedContact("mentee", frozenset({"role-mentee", "onboarding-started"}))),
        ("b@example.test", ObservedContact(None)),
        ("c@example.test", ObservedContact(None)),
    ]
    assert len(seen) == 2


def test_a_contact_pager_that_never_ends_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.infra.clients import emailit_audiences

    monkeypatch.setattr(emailit_audiences, "MAX_PAGES", 2)
    client = emailit(
        {("GET", f"/v2/contacts?page={n}&limit=100"): listed(next_page="/v2/next") for n in (1, 2)},
        [],
    )

    with pytest.raises(EmailitError, match="more than 2 pages"):
        list(client.listed_contacts())


def test_a_pager_that_never_ends_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.infra.clients import emailit_audiences

    monkeypatch.setattr(emailit_audiences, "MAX_PAGES", 2)
    pages = f"/v2/audiences/{AUDIENCE}/subscribers?page="
    client = emailit(
        {("GET", f"{pages}{n}&limit=100"): listed(next_page="/v2/next") for n in (1, 2)}, []
    )

    with pytest.raises(EmailitError, match="more than 2 pages"):
        list(client.subscribers(AUDIENCE))
