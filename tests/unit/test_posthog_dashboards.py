"""PostHog dashboards as code (decision 341): the definitions match admin
Analytics, and the sync rewrites the repo's items in place over a fake PostHog."""

from __future__ import annotations

import datetime as dt
import importlib.util
import itertools
import json
import logging
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from tests.posthog_fakes import HOST, KEY, PREFIX, FakePostHog, FakeSession, stub_reads

from app.core.errors import UpstreamError
from app.domain.analytics_behaviour import EVERYONE, FUNNELS
from app.domain.mentor_stats import Window
from app.infra.clients.posthog_admin import MAX_PAGES, PostHogAdmin, PostHogAnswerError
from app.infra.clients.posthog_reader import funnel_query, not_internal
from app.infra.posthog_dashboards import run as sync_run
from app.infra.posthog_dashboards.definitions import (
    ACTIVE_USERS,
    DASHBOARDS,
    MANAGED_TAG,
    MENTOR_ACTIVATION_EVENTS,
    WEEKLY_RETENTION,
    insight_query,
)
from app.infra.posthog_dashboards.sync import described, managed_key, sync

INSIGHTS = sum(len(d.insights) for d in DASHBOARDS)
BOARDS = len(DASHBOARDS)


def _all_insights() -> list[Any]:
    return [insight for dashboard in DASHBOARDS for insight in dashboard.insights]


# --- The definitions -----------------------------------------------------------


def test_every_funnel_insight_is_the_admin_query_but_for_its_window() -> None:
    window = Window(
        since=dt.datetime(2026, 11, 1, tzinfo=dt.UTC), until=dt.datetime(2026, 11, 8, tzinfo=dt.UTC)
    )
    internal = [uuid4(), uuid4()]
    funnels = [i for i in _all_insights() if i.funnel is not None]
    assert {i.funnel for i in funnels} == {
        "signup",
        "booking",
        "mentee_activation",
        "mentor_application",
    }
    for insight in funnels:
        ours = dict(insight_query(insight, internal)["source"])
        theirs = funnel_query(FUNNELS[insight.funnel], EVERYONE, window, internal)
        # A relative range for the asked window, and a breakdown funnel adds
        # PostHog's own breakdown. Everything else, filterTestAccounts and the
        # exclusion included, is the same.
        assert ours.pop("dateRange") == {"date_from": "-30d"}
        theirs.pop("dateRange")
        ours.pop("breakdownFilter", None)
        assert ours == theirs, insight.name


def test_mentor_activation_from_events_keeps_the_database_funnels_steps() -> None:
    steps = MENTOR_ACTIVATION_EVENTS.steps
    assert [s.events for s in steps] == [
        ("mentor_listed",),
        ("availability_set",),
        ("session_type_created",),
        ("booking_received",),
        ("session_delivered",),
    ]
    assert [s.label for s in steps] == [s.label for s in FUNNELS["mentor_activation"].steps]
    assert MENTOR_ACTIVATION_EVENTS.window_days == 30
    assert not MENTOR_ACTIVATION_EVENTS.in_database


def test_each_dashboard_lists_its_insights() -> None:
    # Laid out by the 2027 bets for the weekly founder review (owner,
    # 2026-12-17); proving outcomes has no events yet (issue #837).
    assert {d.name: [i.name for i in d.insights] for d in DASHBOARDS} == {
        "Bet: 100,000 minutes": [
            "Sign-up funnel by source",
            "Sign-up funnel by channel",
            "Mentee activation",
            "Booking funnel by entry point",
            "Session join clicks by role",
            "Session join failures by role",
            "Failed requests by route",
        ],
        "Bet: supply and community": [
            "Mentor application",
            "Mentor activation (events; admin Analytics is exact)",
            "Calendars connected",
            "Mentor profile links shared",
            "Invite links shared",
            "Active users (daily, weekly, monthly)",
            "Weekly retention",
            "Messages sent by role",
            "Writing assist uses by role",
        ],
        "Platform health": [
            "Server errors",
            "Push permission granted",
            "App installs",
        ],
        "Wraps 2026": [
            "Letter funnel",
            "Wrap entry points",
            "Letter scenes viewed",
            "Wrap quiz answers",
            "Platform wrap views by surface",
            "Platform wrap shares by method",
            "Wrap share actions",
        ],
    }


def test_every_key_is_unique() -> None:
    keys = [i.key for i in _all_insights()]
    assert len(set(keys)) == len(keys) == INSIGHTS == 26
    assert len({d.key for d in DASHBOARDS}) == len(DASHBOARDS) == 4


def test_every_insight_leaves_internal_accounts_out_as_admin_analytics_does() -> None:
    internal = [uuid4()]
    for insight in _all_insights():
        query = insight_query(insight, internal)
        assert query["kind"] == "InsightVizNode"
        source = query["source"]
        assert source["filterTestAccounts"] is False, insight.name
        assert source["properties"][0] == not_internal(internal), insight.name
        assert str(internal[0]) in source["properties"][0]["key"]
        assert source["dateRange"] == (
            {"date_from": "-8w"}
            if insight is WEEKLY_RETENTION
            # The wraps from the week before launch, wherever today is.
            else {"date_from": "2026-12-14"}
            if insight.key.startswith("wrap_")
            else {"date_from": "-30d"}
        )


def test_active_users_counts_daily_weekly_and_monthly_by_role() -> None:
    source = insight_query(ACTIVE_USERS, [])["source"]
    assert [(s["event"], s["math"]) for s in source["series"]] == [
        (None, "dau"),
        (None, "weekly_active"),
        (None, "monthly_active"),
    ]
    assert source["breakdownFilter"] == {"breakdown": "role", "breakdown_type": "person"}
    assert source["interval"] == "day"
    assert ACTIVE_USERS.key == "active_users"


def test_weekly_retention_returns_on_any_event_over_eight_weeks_by_role() -> None:
    internal = [uuid4()]
    source = insight_query(WEEKLY_RETENTION, internal)["source"]
    assert source["kind"] == "RetentionQuery"
    retention = source["retentionFilter"]
    assert (retention["period"], retention["totalIntervals"]) == ("Week", 8)
    assert retention["targetEntity"] == retention["returningEntity"]
    assert retention["targetEntity"]["id"] is None
    assert retention["targetEntity"]["kind"] == "EventsNode"
    assert source["breakdownFilter"] == {"breakdown": "role", "breakdown_type": "person"}
    assert source["properties"] == [not_internal(internal)]
    assert source["filterTestAccounts"] is False
    assert WEEKLY_RETENTION.key == "weekly_retention"


def test_breakdowns_and_trend_filters_are_the_asked_ones() -> None:
    by_name = {i.name: i.source for i in _all_insights()}
    assert by_name["Sign-up funnel by channel"]["breakdownFilter"] == {
        "breakdown": "signup_channel",
        "breakdown_type": "person",
    }
    assert by_name["Booking funnel by entry point"]["breakdownFilter"]["breakdown_type"] == "event"
    assert by_name["Messages sent by role"]["breakdownFilter"]["breakdown"] == "role"
    assert by_name["Messages sent by role"]["interval"] == "day"
    shared = by_name["Mentor profile links shared"]["series"][0]
    assert [(p["key"], p["value"]) for p in shared["properties"]] == [
        ("kind", ["mentor_profile"]),
        ("own", ["true"]),
    ]
    assert by_name["Server errors"]["series"][0]["event"] == "$exception"


def _wraps() -> dict[str, dict[str, Any]]:
    (wraps,) = [d for d in DASHBOARDS if d.key == "wraps_2026"]
    return {i.key: i.source for i in wraps.insights}


def test_the_letter_funnel_runs_from_entry_to_a_download_in_the_2026_edition() -> None:
    funnel = _wraps()["wrap_letter_funnel"]
    assert funnel["kind"] == "FunnelsQuery"
    steps = funnel["series"]
    assert [s["event"] for s in steps[:4]] == [
        "wrap_entry_viewed",
        "wrap_letter_opened",
        "wrap_goals_set",
        "wrap_letter_sealed",
    ]
    edition = {"type": "event", "key": "edition", "operator": "exact", "value": ["mentor_2026"]}
    assert all(s["properties"][0] == edition for s in steps)
    # Either download completes it.
    assert steps[4]["event"] is None
    assert steps[4]["properties"][1:] == [
        {"type": "hogql", "key": "event IN ('wrap_carousel_downloaded', 'wrap_letter_downloaded')"}
    ]
    assert funnel["properties"] == []
    assert funnel["funnelsFilter"]["funnelWindowInterval"] == 30


def test_the_wrap_trends_break_down_by_what_the_client_sends() -> None:
    wraps = _wraps()
    by = {key: wraps[key]["breakdownFilter"] for key in wraps if "breakdownFilter" in wraps[key]}
    assert by == {
        "wrap_entry_points": {"breakdown": "entry", "breakdown_type": "event"},
        "wrap_scenes_viewed": {"breakdown": "scene_key", "breakdown_type": "event"},
        "wrap_quiz_answers": {"breakdown": "correct", "breakdown_type": "event"},
        "wrap_platform_views": {"breakdown": "surface", "breakdown_type": "event"},
        "wrap_platform_shares": {"breakdown": "method", "breakdown_type": "event"},
    }
    assert [s["event"] for s in wraps["wrap_scenes_viewed"]["series"]] == ["wrap_scene_viewed"]
    assert [s["event"] for s in wraps["wrap_quiz_answers"]["series"]] == ["wrap_quiz_answered"]
    assert [s["event"] for s in wraps["wrap_platform_views"]["series"]] == ["wrap_platform_viewed"]
    assert [s["event"] for s in wraps["wrap_platform_shares"]["series"]] == ["wrap_platform_shared"]
    assert [s["event"] for s in wraps["wrap_share_actions"]["series"]] == [
        "wrap_post_copied",
        "wrap_carousel_downloaded",
        "wrap_letter_downloaded",
    ]


# --- The sync -------------------------------------------------------------------


@pytest.fixture
def internal() -> list[UUID]:
    return [uuid4(), uuid4()]


@pytest.fixture
def posthog() -> FakePostHog:
    return FakePostHog()


def test_first_apply_creates_everything_and_a_second_writes_nothing(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    """An item already as the repo defines it is left alone (decision 344):
    the daily run writes only what changed."""
    first = sync(posthog.admin(), internal, apply=True)
    assert {c.action for c in first.changes} == {"create"}
    assert len(posthog.rows["dashboards"]) == BOARDS
    assert len(posthog.rows["insights"]) == INSIGHTS
    before = len(posthog.writes)

    second = sync(posthog.admin(), internal, apply=True)

    assert {c.action for c in second.changes} == {"unchanged"}
    assert len(second.changes) == len(first.changes) == BOARDS + INSIGHTS
    assert len(posthog.rows["dashboards"]) == BOARDS
    assert len(posthog.rows["insights"]) == INSIGHTS
    assert posthog.writes[before:] == []
    assert second.counts() == {
        "created": 0,
        "rewritten": 0,
        "deleted": 0,
        "unchanged": BOARDS + INSIGHTS,
        "internal": 2,
    }


def test_insights_land_on_their_dashboard_with_the_internal_ids(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    dashboards = {d["name"]: d["id"] for d in posthog.rows["dashboards"]}
    insight = next(i for i in posthog.rows["insights"] if i["name"] == "Server errors")
    assert insight["dashboards"] == [dashboards["Platform health"]]
    assert insight["tags"] == [MANAGED_TAG]
    exclusion = insight["query"]["source"]["properties"][0]["key"]
    assert all(str(user) in exclusion for user in internal)


def test_a_new_internal_account_is_left_out_on_the_next_run(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    newcomer = uuid4()
    plan = sync(posthog.admin(), [*internal, newcomer], apply=True)
    for insight in posthog.rows["insights"]:
        assert str(newcomer) in insight["query"]["source"]["properties"][0]["key"]
    # Every insight lists the ids; the dashboards do not.
    assert {(c.kind, c.action) for c in plan.changes} == {
        ("insight", "rewrite"),
        ("dashboard", "unchanged"),
    }


def test_hand_edits_are_overwritten_from_the_repo(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    row = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    original = row["query"]
    row["query"] = {"kind": "InsightVizNode", "source": {"kind": "TrendsQuery"}}
    other = next(i for i in posthog.rows["insights"] if i["name"] == "Server errors")
    other["tags"] = [MANAGED_TAG, "added by hand"]

    plan = sync(posthog.admin(), internal, apply=True)

    assert row["query"] == original
    assert other["tags"] == [MANAGED_TAG]
    rewritten = [c.name for c in plan.changes if c.action == "rewrite"]
    assert sorted(rewritten) == ["App installs", "Server errors"]


def test_a_renamed_definition_updates_in_place(posthog: FakePostHog, internal: list[UUID]) -> None:
    sync(posthog.admin(), internal, apply=True)
    row = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    dash = next(d for d in posthog.rows["dashboards"] if d["name"] == "Platform health")
    # As if the repo had named them differently before: the key still matches.
    row["name"], dash["name"] = "Installs (old name)", "Health (old name)"

    plan = sync(posthog.admin(), internal, apply=True)

    assert (row["name"], dash["name"]) == ("App installs", "Platform health")
    assert "create" not in {c.action for c in plan.changes}
    assert len(posthog.rows["insights"]) == INSIGHTS


def test_a_dry_run_writes_nothing(posthog: FakePostHog, internal: list[UUID]) -> None:
    plan = sync(posthog.admin(), internal, apply=False)
    assert posthog.writes == []
    assert {c.action for c in plan.changes} == {"create"}
    assert plan.internal == 2

    sync(posthog.admin(), internal, apply=True)
    writes = len(posthog.writes)
    again = sync(posthog.admin(), internal, apply=False)
    assert len(posthog.writes) == writes
    assert {c.action for c in again.changes} == {"unchanged"}


def test_only_tagged_keyed_items_are_matched_and_retired_or_duplicate_ones_are_deleted(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    # Made by hand first, with our names and even our key line, but untagged.
    someone_elses = posthog.add(
        "dashboards", name="Reliability", tags=[], description=described("x", "reliability")
    )
    lookalike = posthog.add(
        "insights",
        name="App installs",
        tags=[],
        description=described("x", "app_installs"),
        dashboards=[someone_elses["id"]],
    )
    sync(posthog.admin(), internal, apply=True)
    assert len(posthog.rows["dashboards"]) == BOARDS + 1
    ours = posthog.rows["dashboards"][1]["id"]
    retired = posthog.add(
        "insights", name="Old", tags=[MANAGED_TAG], description=described("x", "retired")
    )
    duplicate = posthog.add(
        "insights",
        name="App installs again",
        tags=[MANAGED_TAG],
        description=described("x", "app_installs"),
        dashboards=[ours],
    )

    plan = sync(posthog.admin(), internal, apply=True)

    assert (retired["deleted"], duplicate["deleted"]) == (True, True)
    deleted = [c.name for c in plan.changes if c.action == "delete"]
    assert deleted == ["Old", "App installs again"]
    assert lookalike["deleted"] is False
    assert lookalike["dashboards"] == [someone_elses["id"]]
    assert someone_elses["description"] == described("x", "reliability")
    assert someone_elses["deleted"] is False


def test_a_duplicate_managed_dashboard_is_deleted_and_the_oldest_kept(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    oldest = next(d for d in posthog.rows["dashboards"] if d["name"] == "Platform health")
    copy = posthog.add(
        "dashboards", name="Platform health", tags=[MANAGED_TAG], description=oldest["description"]
    )

    plan = sync(posthog.admin(), internal, apply=True)

    assert (oldest["deleted"], copy["deleted"]) == (False, True)
    assert [(c.kind, c.action) for c in plan.changes if c.action == "delete"] == [
        ("dashboard", "delete")
    ]
    installs = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    assert installs["dashboards"] == [oldest["id"]]


def test_a_dry_run_plans_exactly_what_an_apply_then_does(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    gone = next(d for d in posthog.rows["dashboards"] if d["name"] == "Platform health")
    gone["deleted"] = True

    planned = sync(posthog.admin(), internal, apply=False)
    applied = sync(posthog.admin(), internal, apply=True)

    assert planned.changes == applied.changes
    assert ("dashboard", "Platform health", "create") in [
        (c.kind, c.name, c.action) for c in planned.changes
    ]
    reliability = next(
        d for d in posthog.rows["dashboards"] if d["name"] == "Platform health" and not d["deleted"]
    )
    installs = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    assert reliability["id"] in installs["dashboards"]


def test_a_key_line_with_windows_line_ends_still_matches() -> None:
    row = {"tags": [MANAGED_TAG], "description": described("note", "app_installs")}
    row["description"] = row["description"].replace("\n", "\r\n") + "\r"
    assert managed_key(row) == "app_installs"


def test_an_insight_moved_by_hand_goes_back_to_its_one_managed_dashboard(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    sync(posthog.admin(), internal, apply=True)
    dashboards = {d["name"]: d["id"] for d in posthog.rows["dashboards"]}
    row = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    row["dashboards"] = [
        dashboards["Bet: supply and community"],
        dashboards["Platform health"],
        999,
    ]

    sync(posthog.admin(), internal, apply=True)

    assert sorted(row["dashboards"]) == sorted([dashboards["Platform health"], 999])


@pytest.mark.parametrize("lost", ["tag", "key"])
def test_an_item_that_lost_its_tag_or_key_is_deleted_and_the_run_stops(
    posthog: FakePostHog, internal: list[UUID], lost: str
) -> None:
    if lost == "tag":
        posthog.keep_tags = False
    else:
        posthog.keep_keys = False
    with pytest.raises(UpstreamError, match="did not keep"):
        sync(posthog.admin(), internal, apply=True)
    (made,) = posthog.rows["dashboards"]
    assert made["deleted"] is True
    assert posthog.writes[-1] == ("PATCH", f"{PREFIX}/dashboards/{made['id']}/", {"deleted": True})


def _asked(posthog: FakePostHog, seen: list[httpx.Request]) -> PostHogAdmin:
    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return posthog(request)

    client = httpx.Client(transport=httpx.MockTransport(record))
    return PostHogAdmin(api_host=HOST, project_id="42", api_key=KEY, client=client)


def test_lists_follow_next_but_only_ever_ask_this_project(posthog: FakePostHog) -> None:
    for i in range(9):
        posthog.add("insights", name=f"i{i}", tags=[])
    # Another host and PostHog's newer environments path: only the query is used.
    posthog.next_url = "https://elsewhere.example.test/api/environments/42/insights/"
    seen: list[httpx.Request] = []

    rows = _asked(posthog, seen).insights()

    assert [r["name"] for r in rows] == [f"i{i}" for i in range(9)]
    assert len(seen) == 3
    assert {(r.url.host, r.url.path) for r in seen} == {
        ("posthog.example.test", f"{PREFIX}/insights/")
    }
    assert [r.url.params.get("offset") for r in seen] == [None, "4", "8"]


def test_a_next_that_repeats_a_page_stops_the_list(posthog: FakePostHog) -> None:
    for i in range(9):
        posthog.add("insights", name=f"i{i}", tags=[])

    def stuck(request: httpx.Request) -> httpx.Response:
        body = json.loads(posthog(request).content)
        body["next"] = f"{HOST}{PREFIX}/insights/?limit=4&offset=4"
        return httpx.Response(200, json=body)

    client = httpx.Client(transport=httpx.MockTransport(stuck))
    admin = PostHogAdmin(api_host=HOST, project_id="42", api_key=KEY, client=client)
    with pytest.raises(PostHogAnswerError, match="repeated"):
        admin.insights()


def test_a_list_past_the_page_cap_stops() -> None:
    pages = itertools.count(1)

    def endless(_: httpx.Request) -> httpx.Response:
        following = f"{HOST}{PREFIX}/insights/?offset={next(pages)}"
        return httpx.Response(200, json={"results": [], "next": following})

    client = httpx.Client(transport=httpx.MockTransport(endless))
    admin = PostHogAdmin(api_host=HOST, project_id="42", api_key=KEY, client=client)
    with pytest.raises(PostHogAnswerError, match=f"past {MAX_PAGES} pages"):
        admin.insights()
    assert next(pages) == MAX_PAGES + 1


# --- The script -------------------------------------------------------------


def _script() -> ModuleType:
    path = Path(__file__).parents[2] / "scripts" / "sync_posthog_dashboards.py"
    spec = importlib.util.spec_from_file_location("sync_posthog_dashboards", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Engine:
    async def dispose(self) -> None:
        return None


def _reading(
    monkeypatch: pytest.MonkeyPatch, script: ModuleType, internal: list[UUID], *, free: bool = True
) -> None:
    """The script's own engine, stubbed: its reads return ``internal``."""
    monkeypatch.setattr(script, "create_database_engine", lambda _settings: _Engine())
    monkeypatch.setattr(script, "create_session_factory", lambda _engine: FakeSession)
    stub_reads(monkeypatch, internal, free=free)


def test_the_script_prints_the_plan(
    posthog: FakePostHog,
    internal: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = _script()
    _reading(monkeypatch, script, internal)
    assert script.run(False, posthog.admin()) == 0
    out = capsys.readouterr().out.splitlines()
    assert "dashboard create: Platform health" in out
    assert "insight create: Server errors" in out
    assert "insight create: Weekly retention" in out
    assert out[-3:] == [
        "internal accounts left out of every insight: 2",
        "--apply rewrites every managed item from the repo, hand edits included",
        "dry run: nothing written",
    ]


def test_a_failure_says_what_was_written_and_never_the_key(
    internal: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    script = _script()
    posthog = FakePostHog()

    def refuse_insights(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/insights/"):
            return httpx.Response(403, text=f"key {KEY} lacks insight:write")
        return posthog(request)

    client = httpx.Client(transport=httpx.MockTransport(refuse_insights))
    admin = PostHogAdmin(api_host=HOST, project_id="42", api_key=KEY, client=client)
    _reading(monkeypatch, script, internal)
    caplog.set_level(logging.DEBUG)

    assert script.run(True, admin) == 1

    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.startswith(("written", "failed"))]
    assert len(lines) == 2
    assert lines[0] == f"written before the failure: dashboards {BOARDS}"
    assert lines[1].startswith("failed: UpstreamError: PostHog POST /insights/ failed")
    assert "lacks insight:write" in lines[1]
    assert KEY not in out
    assert KEY not in caplog.text


def test_a_malformed_answer_is_one_line_and_a_non_zero_exit(
    internal: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = _script()

    def malformed(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"unexpected": True})

    client = httpx.Client(transport=httpx.MockTransport(malformed))
    admin = PostHogAdmin(api_host=HOST, project_id="42", api_key=KEY, client=client)
    _reading(monkeypatch, script, internal)

    assert script.run(False, admin) == 1

    out = capsys.readouterr().out
    assert [line for line in out.splitlines() if line.startswith("failed:")] == [
        "failed: PostHogAnswerError: PostHog sent a /dashboards/ page without results"
    ]
    assert "written before the failure: nothing" in out


def test_a_bug_keeps_its_traceback(
    posthog: FakePostHog, internal: list[UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _script()
    _reading(monkeypatch, script, internal)

    def broken(*_: Any, **__: Any) -> None:
        raise KeyError("a bug, not PostHog")

    monkeypatch.setattr(sync_run, "sync", broken)
    with pytest.raises(KeyError):
        script.run(False, posthog.admin())


def test_the_script_lists_only_real_changes(
    posthog: FakePostHog,
    internal: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = _script()
    _reading(monkeypatch, script, internal)
    sync(posthog.admin(), internal, apply=True)
    row = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    row["name"] = "Renamed by hand"
    capsys.readouterr()

    assert script.run(False, posthog.admin()) == 0

    out = capsys.readouterr().out.splitlines()
    # Only the plan: the reads' own log lines are not the script's.
    assert [line for line in out if "HTTP Request" not in line] == [
        "insight rewrite: App installs",
        f"unchanged: {BOARDS + INSIGHTS - 1}",
        "internal accounts left out of every insight: 2",
        "--apply rewrites every managed item from the repo, hand edits included",
        "dry run: nothing written",
    ]


def test_the_script_refuses_while_another_sync_runs(
    posthog: FakePostHog,
    internal: list[UUID],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    script = _script()
    _reading(monkeypatch, script, internal, free=False)

    assert script.run(True, posthog.admin()) == 1

    assert capsys.readouterr().out.splitlines() == [
        "another PostHog dashboard sync is running: nothing written"
    ]
    assert posthog.writes == []


def test_an_item_listed_in_another_order_is_unchanged(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    """PostHog keeps no order of tags or dashboards that this relies on."""
    sync(posthog.admin(), internal, apply=True)
    reliability = next(
        d["id"] for d in posthog.rows["dashboards"] if d["name"] == "Platform health"
    )
    row = next(i for i in posthog.rows["insights"] if i["name"] == "App installs")
    row["dashboards"] = [999, reliability]
    sync(posthog.admin(), internal, apply=True)
    row["dashboards"] = [999, reliability]

    plan = sync(posthog.admin(), internal, apply=True)

    assert {c.action for c in plan.changes} == {"unchanged"}


def test_an_insight_on_a_retired_dashboard_moves_off_it(
    posthog: FakePostHog, internal: list[UUID]
) -> None:
    """The layout by bet (2026-12-17) retired four dashboards: an insight on
    one keeps none of its id once the sync deletes it."""
    retired = posthog.add(
        "dashboards",
        name="Engagement",
        tags=[MANAGED_TAG],
        description=described("x", "engagement"),
    )
    posthog.add(
        "insights",
        name="Messages sent by role",
        tags=[MANAGED_TAG],
        description=described("x", "messages_sent"),
        dashboards=[retired["id"]],
    )

    sync(posthog.admin(), internal, apply=True)

    assert retired["deleted"] is True
    supply = next(
        d["id"] for d in posthog.rows["dashboards"] if d["name"] == "Bet: supply and community"
    )
    moved = [i for i in posthog.rows["insights"] if i["name"] == "Messages sent by role"]
    assert [i["dashboards"] for i in moved if not i["deleted"]] == [[supply]]
