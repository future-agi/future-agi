"""The Topics overview reads: E07 GET /tracer/topics/overview/, E08 GET
/tracer/topics/measures/ and E09 GET /tracer/topics/changes/.

They need the topics entitlement (402 without it), answer 404 while Topics
is off and for a project the caller can't read, refuse a bad lens, measure,
compare or window with 400, and are open to Viewers. E07 and E09 need
Topics live (409 topics_off); E08 does not. E07 also answers an API key pair
and a finished report run (the bridge). The routes are mounted here, so the
tests run before the shared urls.py gains them.
"""

from __future__ import annotations

import inspect
import json
import uuid
from contextlib import contextmanager
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.urls import include, path
from django.utils import timezone
from rest_framework import status
from rest_framework.schemas.inspectors import ViewInspector
from rest_framework.test import APIClient

from accounts.models.user import OrgApiKey
from tfc.middleware.workspace_context import clear_workspace_context
from tracer import topics_urls
from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import analytics, changes, faults, scope, store
from tracer.services.topics.explore import hurt_snapshot
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.overview import (
    TopicChangesView,
    TopicMeasuresView,
    TopicOverviewView,
    TopicsApiView,
)

OVERVIEW = "/tracer/topics/overview/"
MEASURES = "/tracer/topics/measures/"
CHANGES = "/tracer/topics/changes/"
PUBLIC = "/tracer/v1/projects/{}/topics/"

urlpatterns = [
    path(
        "tracer/v1/projects/<uuid:project_id>/topics/",
        TopicsApiView.as_view(),
        name="topics-api-list-under-test",
    ),
    path(
        "tracer/topics/overview/",
        TopicOverviewView.as_view(),
        name="topics-overview-under-test",
    ),
    path(
        "tracer/topics/measures/",
        TopicMeasuresView.as_view(),
        name="topics-measures-under-test",
    ),
    path(
        "tracer/topics/changes/",
        TopicChangesView.as_view(),
        name="topics-changes-under-test",
    ),
    path("", include("tfc.urls")),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

NOW = timezone.now().replace(microsecond=0)
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def read(client, route, project, **query):
    return client.get(route, {"project_id": str(project.id), **query})


def fact(project, owner, **fields):
    started = fields.pop("started_at", NOW - timedelta(hours=1))
    row = {
        "user_id": "",
        "started_at": started,
        "last_seen_at": started,
        "summary": "A session",
        "lens_readings": {},
        "outcome": fields.pop("outcome", "resolved"),
        "sentiment": None,
        "feeling": "",
        "failure_present": False,
        "failure_mode": "",
        "signals": {},
        "no_tool": False,
        "silent_failure": False,
        "language": "",
        "quotes": [],
        "broke_turn": None,
        "metrics": {},
        "attrs": {},
        "evals": {},
        "embeddings": {},
        "embed_model": "hash-v1",
        "reading_mode": "model",
        "read_at": started,
    }
    row.update(fields)
    made = store.upsert_fact(project, "sessions", str(uuid.uuid4()), **row)
    store.assign(
        project, "want", made, str(owner.id), assigned_by="centroid", taxonomy_version=1
    )
    return made


# ─── Licence, switch and scope ──────────────────────────────────────────────
@pytest.mark.parametrize("route", [OVERVIEW, MEASURES, CHANGES])
def test_every_read_needs_the_entitlement(auth_client, observe_project, route):
    live(observe_project)
    enterprise("instant_eval")
    response = read(auth_client, route, observe_project)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.content


@pytest.mark.parametrize("route", [OVERVIEW, MEASURES, CHANGES])
def test_every_read_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on, route
):
    live(observe_project)
    topics_on.TOPICS_TAB = False
    assert (
        read(auth_client, route, observe_project).status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.parametrize("route", [OVERVIEW, MEASURES, CHANGES])
def test_a_project_the_caller_cant_read_is_not_found(
    auth_client, organization, user, route
):
    other = elsewhere(organization, user)
    live(other)
    assert read(auth_client, route, other).status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.parametrize("route", [OVERVIEW, CHANGES])
@pytest.mark.parametrize("config_status", [None, TopicConfigStatus.OFF])
def test_live_reads_need_topics_live(
    auth_client, observe_project, route, config_status
):
    if config_status is not None:
        TopicConfig.objects.create(project=observe_project, status=config_status)
    response = read(auth_client, route, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "topics_off"


def test_the_catalog_works_while_topics_is_off(auth_client, observe_project):
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.OFF)
    response = read(auth_client, MEASURES, observe_project, lens="short")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["default"] == "ended_badly"
    # Falls short's own measure leads, under This grouping.
    assert result["groups"][0]["id"] == "grouping"
    assert result["groups"][1]["id"] == "builtin"


# ─── Validation ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "query",
    [
        {"lens": "nobody-made-this"},
        {"lens": "did"},
        {"measure": "Resolution Rate"},
        {"measure": "attr:x' OR 1=1 --"},
        {"compare": "last-week"},
        {"compare": "release:not-a-uuid"},
        {"start": "2026-12-09T00:00:00Z", "end": "2026-12-09T00:00:00Z"},
        {"start": "2026-12-09T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        {"start": "2026-08-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        # "unresolved" is a sort now (Most unresolved): a name no sort has.
        {"sort": "loudest"},
    ],
    ids=[
        "unknown_lens",
        "map_only_lens",
        "bad_measure",
        "sql_measure",
        "bad_compare",
        "bad_release",
        "empty_window",
        "reversed_window",
        "window_over_92_days",
        "bad_sort",
    ],
)
def test_bad_overview_requests_are_refused(auth_client, observe_project, query):
    live(observe_project)
    response = read(auth_client, OVERVIEW, observe_project, **query)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_an_unknown_release_is_refused_with_its_code(auth_client, observe_project):
    live(observe_project)
    response = read(
        auth_client, OVERVIEW, observe_project, compare=f"release:{uuid.uuid4()}"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "unknown_release"


# ─── E07 ────────────────────────────────────────────────────────────────────
def test_the_overview_of_a_live_lens(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    fact(observe_project, refunds)
    fact(observe_project, refunds, outcome="unresolved")
    response = read(auth_client, OVERVIEW, observe_project, lens="want")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["source"] == "live"
    assert result["unit_label"] == {"one": "session", "many": "sessions"}
    assert result["topics"][0]["name"] == "Refunds"
    assert result["topics"][0]["measure"]["value"] == pytest.approx(0.5)
    assert result["filters_note"] is None


def test_the_overview_draws_the_measure_a_day_only_when_asked(
    auth_client, observe_project
):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    fact(observe_project, refunds)
    fact(observe_project, refunds, outcome="unresolved")

    response = read(auth_client, OVERVIEW, observe_project, lens="want")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["topics"][0]["measure_daily"] == []

    # Over time's read: each topic's measure a day, beside its sessions.
    response = read(
        auth_client, OVERVIEW, observe_project, lens="want", daily_measure="true"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    row = response.json()["result"]["topics"][0]
    assert row["name"] == "Refunds"
    read_days = [p["value"] for p in row["measure_daily"] if p["value"] is not None]
    assert read_days == [pytest.approx(0.5)]
    assert [p["date"] for p in row["measure_daily"]] == [
        p["date"] for p in row["sparkline"]
    ]


def test_filters_narrow_the_overview_and_are_described(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    kept = fact(observe_project, refunds)
    fact(observe_project, refunds, outcome="unresolved")
    calls = []

    def matching(project_id, unit, filters, window, limit=50000):
        calls.append((project_id, unit, window))
        return {kept.unit_id}

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)
    response = read(
        auth_client, OVERVIEW, observe_project, filters=json.dumps([ERRORED])
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["totals"]["matched_sessions"] == 1
    assert result["totals"]["sessions"] == 2
    assert result["filters_note"] == "Status is ERROR"
    assert calls[0][0] == str(observe_project.id)
    assert calls[0][1] == "sessions"


# The list read its week's units, then its compare window's and its chart's
# 14 days, one ClickHouse read after the other before the first number.
def test_a_cold_filter_reads_the_next_windows_beside_the_first(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    kept = fact(observe_project, topic(observe_project, "Refunds"))
    monkeypatch.setattr(
        scope, "matching_unit_ids", lambda *args, **kwargs: {kept.unit_id}
    )
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)
    monkeypatch.setattr(scope, "is_kept", lambda *args: unread is False)
    real = analytics.prefetch
    ahead = []

    def prefetch_scopes(project, config, window, compare, filters):
        ahead.append((compare, filters))

    def prefetch(calls, **kwargs):
        calls = list(calls)
        together.append(len(calls))
        return real(calls, **kwargs)

    @contextmanager
    def beside(*calls):
        # In a reader of its own; the test's transaction has none.
        started.append(len(calls))
        for call in calls:
            call()
        yield

    monkeypatch.setattr(analytics, "prefetch_scopes", prefetch_scopes)
    monkeypatch.setattr(analytics, "prefetch", prefetch)
    monkeypatch.setattr(analytics, "beside", beside)
    for unread in (True, False):
        cache.clear()
        ahead.clear()
        together, started = [], []
        response = read(
            auth_client, OVERVIEW, observe_project, filters=json.dumps([ERRORED])
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        # The view starts them with the first when it has to be read; the
        # list looks for them again (kept by then) either way.
        assert len(ahead) == (2 if unread else 1)
        assert started == ([1] if unread else [])
        # The list's own reads at once: its totals, topics, users, days, the
        # week before's topics and counts, and every unit of the window.
        assert 7 in together


MINE = {
    "column_id": "my_annotations",
    "filter_config": {
        "col_type": "ANNOTATION",
        "filter_type": "boolean",
        "filter_op": "equals",
        "filter_value": True,
    },
}


# "My annotations" left unbound compiles to ``0 = 1``: the window was read
# bound, and the week before, the 14 days and the cards were not, so they
# came back empty.
@pytest.mark.parametrize("route", [OVERVIEW, CHANGES])
def test_every_read_of_a_page_takes_the_filters_bound_to_the_requester(
    auth_client, observe_project, user, monkeypatch, route
):
    live(observe_project)
    kept = fact(observe_project, topic(observe_project, "Refunds"))
    fact(
        observe_project,
        topic(observe_project, "Delivery"),
        started_at=NOW - timedelta(days=9),
    )
    asked = []

    def matching(project_id, unit, filters, window, limit=None):
        asked.append((window, filters))
        return scope.UnitIds({kept.unit_id})

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    response = read(auth_client, route, observe_project, filters=json.dumps([MINE]))
    assert response.status_code == status.HTTP_200_OK, response.content
    # The window, and the windows it is set against.
    assert len({window for window, _ in asked}) > 1
    for _, filters in asked:
        assert [item["column_id"] for item in filters] == ["my_annotations"]
        assert filters[0]["filter_config"]["user_id"] == str(user.pk)


def test_filters_the_server_cant_read_are_refused(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)

    def refuse(*args, **kwargs):
        raise scope.ScopeUnavailable("These filters can't be read on the server.")

    monkeypatch.setattr(scope, "matching_unit_ids", refuse)
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)
    response = read(
        auth_client, OVERVIEW, observe_project, filters=json.dumps([ERRORED])
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "filters_unreadable"


def report_run(project):
    config = InsightConfig.objects.create(
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        name="What users want",
        unit="sessions",
        lens="usage",
        question="What are users trying to do?",
    )
    return InsightRun.objects.create(
        config=config,
        project=project,
        organization=project.organization,
        workspace=project.workspace,
        status="completed",
        unit="sessions",
        result={"categories": [{"id": "c1", "name": "Refunds", "level": 1}]},
    )


def test_the_overview_of_a_report_run(auth_client, observe_project, monkeypatch):
    run = report_run(observe_project)
    monkeypatch.setattr(
        store,
        "report_facts",
        lambda run, lens: [
            {"unit_id": "u1", "outcome": "resolved", "topic_id": "c1"},
            {"unit_id": "u2", "outcome": "unresolved", "topic_id": "c1"},
        ],
    )
    response = read(
        auth_client,
        OVERVIEW,
        observe_project,
        source="insights_report",
        run_id=str(run.id),
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["source"] == "insights_report"
    assert result["sample"]["run_id"] == str(run.id)
    assert result["compare"]["mode"] == "none"
    assert [t["name"] for t in result["topics"]] == ["Refunds"]
    assert result["topics"][0]["measure"]["value"] == pytest.approx(0.5)


def test_a_report_read_needs_its_run(auth_client, observe_project):
    response = read(auth_client, OVERVIEW, observe_project, source="insights_report")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    missing = read(
        auth_client,
        OVERVIEW,
        observe_project,
        source="insights_report",
        run_id=str(uuid.uuid4()),
    )
    assert missing.status_code == status.HTTP_404_NOT_FOUND


class _Client(APIClient):
    """Starts each request from an empty workspace scope, as the app does."""

    def request(self, **kwargs):
        clear_workspace_context()
        try:
            return super().request(**kwargs)
        finally:
            clear_workspace_context()


def test_the_overview_answers_an_api_key_pair(observe_project):
    live(observe_project)
    key = OrgApiKey.no_workspace_objects.create(
        name="Topics key",
        organization=observe_project.organization,
        type="system",
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    # Set exactly, whatever workspace context the test runs in.
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(
        workspace=observe_project.workspace
    )
    key.refresh_from_db()
    client = _Client()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(observe_project.workspace_id),
    )
    response = read(client, OVERVIEW, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


# ─── The public Topics read (Copy API call) ────────────────────────────────
def _key_client(project) -> _Client:
    key = OrgApiKey.no_workspace_objects.create(
        name="Topics key",
        organization=project.organization,
        type="system",
        enabled=True,
        api_key=uuid.uuid4().hex,
        secret_key=uuid.uuid4().hex,
    )
    OrgApiKey.no_workspace_objects.filter(id=key.id).update(workspace=project.workspace)
    key.refresh_from_db()
    client = _Client()
    client.credentials(
        HTTP_X_API_KEY=key.api_key,
        HTTP_X_SECRET_KEY=key.secret_key,
        HTTP_X_WORKSPACE_ID=str(project.workspace_id),
    )
    return client


@pytest.mark.parametrize("days", [7, 30])
def test_the_public_topics_read_lists_a_relative_range(
    observe_project, monkeypatch, days
):
    # The copied command reads the latest list whenever it runs: its range
    # ends on the next whole hour, as the Topics page's window does.
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    fact(observe_project, refunds)
    fact(observe_project, refunds, outcome="unresolved")
    seen = {}
    overview = analytics.overview

    def spy(project, lens, **kwargs):
        seen.update(kwargs, lens=lens)
        return overview(project, lens, **kwargs)

    monkeypatch.setattr(analytics, "overview", spy)
    before = timezone.now()
    response = _key_client(observe_project).get(
        PUBLIC.format(observe_project.id),
        {"lens": "want", "measure": "resolution_rate", "range": f"{days}d"},
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["source"] == "live"
    assert result["topics"][0]["name"] == "Refunds"
    assert result["topics"][0]["measure"]["value"] == pytest.approx(0.5)
    start, end = seen["window"]
    assert end - start == timedelta(days=days)
    assert (end.minute, end.second, end.microsecond) == (0, 0, 0)
    assert before <= end <= before + timedelta(hours=1)
    assert seen["lens"] == "want"
    assert seen["measure_id"] == "resolution_rate"
    assert seen["compare"] == "prev7"


@pytest.mark.django_db(transaction=True)
def test_the_public_topics_read_is_the_list_as_it_is_now(
    auth_client, observe_project, monkeypatch
):
    """A script calls it once: it is not answered with the list from before a
    new batch, as the page is, which asks again."""
    cache.clear()
    live(observe_project)
    refunds = topic(observe_project, "Refunds")
    fact(observe_project, refunds)
    monkeypatch.setattr(analytics, "REBUILD_EVERY_S", 0)
    monkeypatch.setattr(analytics, "_rebuild_later", lambda lock, rebuild: True)
    end = NOW + timedelta(hours=1)
    window = {
        "start": (end - timedelta(days=7)).isoformat(),
        "end": end.isoformat(),
    }

    def listed(response):
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        return result["topics"][0]["sessions"], "refreshing" in result

    def page():
        return listed(read(auth_client, OVERVIEW, observe_project, **window))

    def script():
        return listed(auth_client.get(PUBLIC.format(observe_project.id), window))

    assert page() == (1, False)
    fact(observe_project, refunds, read_at=NOW + timedelta(minutes=5))
    assert page() == (1, True)
    assert script() == (2, False)
    # The page finds what the script's call read.
    assert page() == (2, False)


@pytest.mark.parametrize("bad", ["0d", "93d", "week", "7"])
def test_the_public_topics_read_refuses_a_bad_range(auth_client, observe_project, bad):
    live(observe_project)
    response = auth_client.get(PUBLIC.format(observe_project.id), {"range": bad})
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_the_public_topics_read_keeps_to_the_callers_projects(
    auth_client, organization, user
):
    other = elsewhere(organization, user)
    live(other)
    response = auth_client.get(PUBLIC.format(other.id), {"range": "7d"})
    assert response.status_code == status.HTTP_404_NOT_FOUND


# ─── E09 ────────────────────────────────────────────────────────────────────
def test_the_change_cards(auth_client, observe_project, monkeypatch):
    live(observe_project)
    seen = {}

    def cards(project, lens, **kwargs):
        seen.update(kwargs, lens=lens)
        return {"hero_id": None, "cards": []}

    monkeypatch.setattr(changes, "cards", cards)
    response = read(
        auth_client, CHANGES, observe_project, lens="want", compare="prev30"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"hero_id": None, "cards": []}
    assert seen["lens"] == "want"
    assert seen["compare"] == "prev30"
    assert seen["measure_id"] == "resolution_rate"
    assert seen["unit_ids"] is None
    assert seen["filters"] == []


def test_a_bad_release_on_the_cards_is_refused(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)

    def refuse(*args, **kwargs):
        raise analytics.CompareError("release_out_of_range")

    monkeypatch.setattr(changes, "cards", refuse)
    response = read(auth_client, CHANGES, observe_project)
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "release_out_of_range"


# ─── Viewers ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("route", [OVERVIEW, MEASURES, CHANGES])
def test_a_viewer_can_read(
    organization, workspace, observe_project, monkeypatch, route
):
    live(observe_project)
    monkeypatch.setattr(
        changes, "cards", lambda *a, **k: {"hero_id": None, "cards": []}
    )
    response = read(viewer(organization, workspace), route, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


# ─── The E2E fault switch ───────────────────────────────────────────────────
def _wipe_faults():
    for name in faults.READS:
        cache.delete(f"{faults.KEY_PREFIX}:{name}")


@pytest.fixture
def fault_switch(settings, monkeypatch):
    """The fault switch with all four locks open, nothing armed before or
    after the test."""
    settings.TOPICS_FAULT_SWITCH = True
    settings.ENV_TYPE = "local"
    settings.CLOUD_DEPLOYMENT = ""
    monkeypatch.setenv("ENV_TYPE", "test")
    monkeypatch.setattr(
        changes, "cards", lambda *a, **k: {"hero_id": None, "cards": []}
    )
    _wipe_faults()
    yield settings
    _wipe_faults()


def test_an_armed_overview_answers_the_products_own_503(
    auth_client, observe_project, fault_switch
):
    live(observe_project)
    faults.arm("overview", seconds=60, project_id=observe_project.id)
    response = read(auth_client, OVERVIEW, observe_project, lens="want")
    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "topics_data_unavailable"


def test_armed_changes_fail_while_the_overview_still_reads(
    auth_client, observe_project, fault_switch
):
    live(observe_project)
    faults.arm("changes", seconds=60, project_id=str(observe_project.id))
    failed = read(auth_client, CHANGES, observe_project)
    assert failed.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert failed.json()["code"] == "topics_data_unavailable"
    overview = read(auth_client, OVERVIEW, observe_project)
    assert overview.status_code == status.HTTP_200_OK, overview.content


def test_a_fault_armed_for_another_project_leaves_the_reads(
    auth_client, observe_project, fault_switch
):
    live(observe_project)
    for name in ("overview", "changes"):
        faults.arm(name, seconds=60, project_id=uuid.uuid4())
    for route in (OVERVIEW, CHANGES):
        response = read(auth_client, route, observe_project)
        assert response.status_code == status.HTTP_200_OK, response.content


def test_a_shut_switch_ignores_a_read_armed_before_it_shut(
    auth_client, observe_project, fault_switch
):
    live(observe_project)
    for name in ("overview", "changes"):
        faults.arm(name, seconds=60)
    fault_switch.TOPICS_FAULT_SWITCH = False
    for route in (OVERVIEW, CHANGES):
        response = read(auth_client, route, observe_project)
        assert response.status_code == status.HTTP_200_OK, response.content


def test_a_live_overview_marks_the_landing_viewed(
    auth_client, observe_project, fault_switch, monkeypatch
):
    # Who is hit hardest is worked out ahead only for a landing read lately.
    seen = []
    monkeypatch.setattr(hurt_snapshot, "mark_viewed", seen.append)
    live(observe_project)
    faults.arm("overview", seconds=60)
    assert read(auth_client, OVERVIEW, observe_project).status_code == 503
    assert seen == []
    _wipe_faults()
    assert read(auth_client, OVERVIEW, observe_project).status_code == 200
    assert seen == [observe_project.id]


def test_the_first_sort_shows_its_topics_and_what_they_hold_so_far(
    auth_client, observe_project, monkeypatch
):
    """While the first 30 days are sorted the list answers with the counts so
    far, compared with nothing (the days before are sorted last) and with no
    topic called new; every other read of the project still waits."""
    seen: list = []
    monkeypatch.setattr(hurt_snapshot, "mark_viewed", seen.append)
    TopicConfig.objects.create(
        project=observe_project, status=TopicConfigStatus.BACKFILLING, enabled=True
    )
    refunds = topic(observe_project, "Refund status", first_seen_at=NOW)
    for _ in range(40):
        fact(observe_project, refunds)
    for _ in range(35):
        fact(
            observe_project,
            refunds,
            outcome="unresolved",
            started_at=NOW - timedelta(days=9),
        )

    response = read(auth_client, OVERVIEW, observe_project, compare="prev7")

    assert response.status_code == 200, response.content
    result = response.json()["result"]
    assert result["compare"]["mode"] == "none"
    (row,) = result["topics"]
    assert (row["name"], row["sessions"]) == ("Refund status", 40)
    assert row["measure"]["value"] == 1.0
    assert row["measure"]["previous"] is None
    assert row["measure"]["significant"] is False
    assert row["chips"] == []
    assert seen == []
    assert read(auth_client, CHANGES, observe_project).status_code == 409
    public = auth_client.get(PUBLIC.format(observe_project.id))
    assert public.status_code == 409, public.content


def test_paused_project_keeps_its_last_overview_without_permitting_writes(
    auth_client, observe_project
):
    from tfc.utils.general_methods import GeneralMethods
    from tracer.views.topics._common import topics_off

    config = TopicConfig.objects.create(
        project=observe_project, status=TopicConfigStatus.PAUSED_CREDITS, enabled=True
    )
    response = read(auth_client, OVERVIEW, observe_project)
    assert response.status_code == 200, response.content
    assert response.json()["result"]["source"] == "live"
    assert topics_off(GeneralMethods(), config).status_code == 409
    config.refresh_from_db()
    assert config.status == TopicConfigStatus.PAUSED_CREDITS


def test_the_api_reference_holds_every_topics_description_whole():
    """The reference is written from the handlers' docstrings, where a line
    that starts with one word and a colon is read as the title of a section
    of its own: the text from there on is left out."""
    cut = [
        f"{route.callback.cls.__name__}.{method}: {line}"
        for route in topics_urls.urlpatterns
        for method in ("get", "post", "put", "patch", "delete")
        for line in (
            inspect.getdoc(getattr(route.callback.cls, method, None)) or ""
        ).splitlines()
        if ViewInspector.header_regex.match(line)
    ]
    assert cut == []
