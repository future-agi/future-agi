"""The Explore read: GET /tracer/topics/explore/<view>/ (E19).

It needs the topics entitlement and answers 404 while Topics or its Explore
views are off, for an unknown view, and for a project, report run or topic the
caller can't read. Live reads need Topics live (409 otherwise); a report
sample answers only what a sample can draw. Hub filters are resolved to unit
ids once, by the filters' reader, and every view counts only those. Viewers
may read it.

The view modules and the filters' reader are faked through sys.modules, so
these tests pin the dispatcher alone. The route is mounted here too, so the
tests run before the shared urls.py gains it.
"""

from __future__ import annotations

import json
import sys
import time
import types
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache
from django.urls import include, path
from django.utils import timezone
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.models.topics import TopicConfig, TopicConfigStatus
from tracer.services.topics import faults
from tracer.services.topics import scope as topic_scope
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics.explore import TopicExploreView

urlpatterns = [
    path(
        "tracer/topics/explore/<str:view>/",
        TopicExploreView.as_view(),
        name="topics-explore-under-test",
    ),
    path("", include("tfc.urls")),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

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
def explore_on(_keep_service_state, settings, monkeypatch):
    """Licensed, self-hosted, with Topics and its Explore views switched on."""
    switch_on(settings, monkeypatch)
    settings.TOPICS_EXPLORE = True
    return settings


def fake_view(monkeypatch, view, result=None):
    module = types.ModuleType(f"tracer.services.topics.explore.{view}")
    module.calls = []

    def compute(project, **kwargs):
        module.calls.append({"project": project, **kwargs})
        return result or {"items": [{"topic_id": "t1", "sessions": 4}]}

    module.compute = compute
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def fake_scope(monkeypatch, found=None, *, raises=None):
    module = types.ModuleType("tracer.services.topics.scope")
    module.calls = []

    def matching_unit_ids(project_id, unit, filters, window, limit=50000):
        module.calls.append((project_id, unit, filters, window))
        if raises is not None:
            raise raises
        return found

    module.matching_unit_ids = matching_unit_ids
    module.bound_filters = topic_scope.bound_filters
    module.ScopeUnavailable = topic_scope.ScopeUnavailable
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


def read(client, project, view="trends", **query):
    return client.get(
        f"/tracer/topics/explore/{view}/", {"project_id": str(project.id), **query}
    )


def report_run(project, window=None):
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
        scope={"window": window} if window else {},
    )


# ─── Switches and scope ──────────────────────────────────────────────────────
def test_not_found_while_explore_is_off(
    auth_client, observe_project, explore_on, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    explore_on.TOPICS_EXPLORE = False
    assert read(auth_client, observe_project).status_code == 404
    assert trends.calls == []


def test_not_found_while_topics_is_off(
    auth_client, observe_project, explore_on, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    explore_on.TOPICS_TAB = False
    assert read(auth_client, observe_project).status_code == 404
    assert trends.calls == []


def test_an_unknown_view_is_not_found(auth_client, observe_project):
    live(observe_project)
    response = read(auth_client, observe_project, "everything")
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


def test_a_project_in_another_workspace_is_not_found(
    auth_client, organization, user, monkeypatch
):
    other = elsewhere(organization, user)
    live(other)
    trends = fake_view(monkeypatch, "trends")
    assert read(auth_client, other).status_code == status.HTTP_404_NOT_FOUND
    assert trends.calls == []


@pytest.mark.parametrize("config_status", [None, TopicConfigStatus.OFF])
def test_live_reads_need_topics_live(
    auth_client, observe_project, monkeypatch, config_status
):
    if config_status is not None:
        TopicConfig.objects.create(project=observe_project, status=config_status)
    trends = fake_view(monkeypatch, "trends")
    response = read(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "topics_off"
    assert trends.calls == []


def test_a_viewer_can_read(organization, workspace, observe_project, monkeypatch):
    live(observe_project)
    fake_view(monkeypatch, "trends")
    response = read(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


# ─── Validation ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "query",
    [
        {"source": "insights_report"},
        {"compare": "last-week"},
        {"compare": "release:not-a-uuid"},
        {"measure": "Resolution Rate"},
        {"measure": "eval:123"},
        {"attributes": "plan_tier"},
        {"attributes": json.dumps({"key": "plan_tier"})},
        {"attributes": json.dumps([f"key_{n}" for n in range(13)])},
        {"attributes": json.dumps(["plan_tier", "plan_tier"])},
        {"attributes": json.dumps(["plan_tier", ""])},
        {"split": json.dumps({"key": "plan_tier", "type": "magic"})},
        {"start": "2026-12-09T00:00:00Z", "end": "2026-12-09T00:00:00Z"},
        {"start": "2026-12-09T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        {"start": "2026-08-01T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        {"lens": "did"},
        {"lens": "nobody-made-this"},
    ],
    ids=[
        "report_without_run",
        "bad_compare",
        "bad_release",
        "bad_measure",
        "bad_eval_measure",
        "attributes_not_json",
        "attributes_not_a_list",
        "attributes_over_12",
        "attributes_repeated",
        "attributes_blank",
        "split_bad_type",
        "empty_window",
        "reversed_window",
        "window_over_92_days",
        "map_only_lens",
        "unknown_lens",
    ],
)
def test_bad_requests_are_refused(auth_client, observe_project, monkeypatch, query):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    response = read(auth_client, observe_project, **query)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert trends.calls == []


def test_a_saved_custom_lens_is_accepted(auth_client, observe_project, monkeypatch):
    live(
        observe_project,
        lenses=[
            "want",
            {"id": "refund-reason", "name": "Refund reason", "question": "Why?"},
        ],
    )
    fake_view(monkeypatch, "trends")
    response = read(auth_client, observe_project, lens="refund-reason")
    assert response.status_code == status.HTTP_200_OK, response.content
    # No taxonomy version yet: the grouping is still sorting.
    assert response.json()["result"]["state"] == "sorting"


def test_a_run_or_topic_of_another_project_is_not_found(
    auth_client, observe_project, organization, user, monkeypatch
):
    live(observe_project)
    other = elsewhere(organization, user)
    trends = fake_view(monkeypatch, "trends")

    foreign_run = report_run(other)
    by_run = read(
        auth_client,
        observe_project,
        source="insights_report",
        run_id=str(foreign_run.id),
    )
    assert by_run.status_code == status.HTTP_404_NOT_FOUND, by_run.content

    foreign_topic = topic(other, "Refunds")
    by_topic = read(auth_client, observe_project, topic_id=str(foreign_topic.id))
    assert by_topic.status_code == status.HTTP_404_NOT_FOUND, by_topic.content
    assert trends.calls == []


# ─── What reaches the view ───────────────────────────────────────────────────
def test_defaults_reach_the_view(auth_client, observe_project, monkeypatch):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    before = timezone.now()

    response = read(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["view"] == "trends"
    assert result["title"] == "New, growing or fading"
    assert result["items"] == [{"topic_id": "t1", "sessions": 4}]
    (call,) = trends.calls
    assert call["project"] == observe_project
    assert call["lens"] == "want"
    assert call["measure_id"] == "resolution_rate"
    assert call["compare"] == "prev7"
    assert call["unit_ids"] is None
    assert call["topic_id"] is None
    assert call["source"] == "live"
    start, end = call["window"]
    assert end >= before
    assert end - start == timedelta(days=7)
    assert call["params"] == {
        "run_id": None,
        "run": None,
        "signal": None,
        "eval_id": None,
        "attributes": None,
        "split": None,
        "grid": False,
        "filters": [],
        "rows_lens": "want",
        "unit": "sessions",
    }


def test_the_short_lens_defaults_to_ended_badly(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    moved = fake_view(monkeypatch, "moved")
    response = read(auth_client, observe_project, "moved", lens="short")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert moved.calls[0]["measure_id"] == "ended_badly"
    assert moved.calls[0]["params"]["rows_lens"] == "short"
    scope_tag = response.json()["result"]["scope_tag"]
    assert scope_tag == "Where AI falls short · Ended badly"


def test_the_config_unit_reaches_the_view(auth_client, observe_project, monkeypatch):
    live(observe_project, unit="traces")
    trends = fake_view(monkeypatch, "trends")
    assert read(auth_client, observe_project).status_code == status.HTTP_200_OK
    assert trends.calls[0]["params"]["unit"] == "traces"


def test_explicit_parameters_reach_the_view(auth_client, observe_project, monkeypatch):
    live(observe_project)
    hurt = fake_view(monkeypatch, "hurt")
    refunds = topic(observe_project, "Refunds")
    split = {"key": "plan_tier", "type": "attribute", "value_type": "string"}

    response = read(
        auth_client,
        observe_project,
        "hurt",
        lens="feel",
        measure="escalation_rate",
        compare="prev30",
        start="2026-11-01T00:00:00Z",
        end="2026-11-15T00:00:00Z",
        topic_id=str(refunds.id),
        attributes=json.dumps(["plan_tier", "model"]),
        split=json.dumps(split),
        grid="1",
        signal="reasked",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    (call,) = hurt.calls
    assert call["lens"] == "feel"
    assert call["measure_id"] == "escalation_rate"
    assert call["compare"] == "prev30"
    assert call["window"] == (
        datetime(2026, 11, 1, tzinfo=UTC),
        datetime(2026, 11, 15, tzinfo=UTC),
    )
    assert call["topic_id"] == str(refunds.id)
    assert call["params"]["attributes"] == ["plan_tier", "model"]
    assert call["params"]["split"] == split
    assert call["params"]["grid"] is True
    assert call["params"]["signal"] == "reasked"
    assert call["params"]["rows_lens"] == "want"


# ─── Filters ─────────────────────────────────────────────────────────────────
def test_filters_narrow_every_view_to_matching_units(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    scope = fake_scope(monkeypatch, found=["u1", "u2"])

    response = read(auth_client, observe_project, filters=json.dumps([ERRORED]))

    assert response.status_code == status.HTTP_200_OK, response.content
    ((project_id, unit, filters, window),) = scope.calls
    (call,) = trends.calls
    assert project_id == str(observe_project.id)
    assert unit == "sessions"
    assert [item["column_id"] for item in filters] == ["status"]
    assert filters == call["params"]["filters"]
    assert window == call["window"]
    assert call["unit_ids"] == {"u1", "u2"}


def test_without_filters_the_reader_is_not_asked(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    scope = fake_scope(monkeypatch, found=["u1"])
    assert read(auth_client, observe_project).status_code == status.HTTP_200_OK
    assert scope.calls == []
    assert trends.calls[0]["unit_ids"] is None


def test_filters_without_their_reader_are_unavailable(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    monkeypatch.setitem(sys.modules, "tracer.services.topics.scope", None)

    response = read(auth_client, observe_project, filters=json.dumps([ERRORED]))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "filters_unavailable"
    assert trends.calls == []


def test_filters_that_take_too_long_are_refused(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    fake_scope(monkeypatch, raises=TimeoutError())

    response = read(auth_client, observe_project, filters=json.dumps([ERRORED]))

    assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert response.json()["code"] == "explore_too_slow"
    assert trends.calls == []


@pytest.mark.parametrize(
    "refusal", [topic_scope.ScopeUnavailable, topic_scope.TooManyUnits]
)
def test_filters_the_server_cannot_read_say_why(
    auth_client, observe_project, monkeypatch, refusal
):
    """As on the other Topics pages: 400 with the reader's own reason."""
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    reason = "These filters keep too many sessions."
    fake_scope(monkeypatch, raises=refusal(reason))

    response = read(auth_client, observe_project, filters=json.dumps([ERRORED]))

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert response.json()["code"] == "filters_unreadable"
    assert reason in json.dumps(response.json())
    assert trends.calls == []


def test_my_annotations_are_the_callers_own(
    auth_client, observe_project, organization, workspace, user, monkeypatch
):
    """The filter is bound to whoever asks, and the answer kept for one
    person is never served to another."""
    live(observe_project)
    trends = fake_view(monkeypatch, "trends")
    scope = fake_scope(monkeypatch, found=["u1"])
    other = viewer(organization, workspace)
    query = {
        "filters": json.dumps(
            [
                {
                    "column_id": "my_annotations",
                    "filter_config": {
                        "col_type": "ANNOTATION",
                        "filter_type": "boolean",
                        "filter_op": "equals",
                        "filter_value": True,
                    },
                }
            ]
        ),
        "start": "2026-12-13T05:00:00Z",
        "end": "2026-12-20T05:00:00Z",
    }

    for client in (auth_client, other, auth_client):
        response = read(client, observe_project, **query)
        assert response.status_code == status.HTTP_200_OK, response.content

    # One read each; the first person's second visit is their kept answer.
    assert len(scope.calls) == len(trends.calls) == 2
    asked_as = [call[2][0]["filter_config"]["user_id"] for call in scope.calls]
    assert asked_as[0] == str(user.id)
    assert asked_as[1] not in ("", None, str(user.id))
    assert trends.calls[0]["params"]["filters"] == scope.calls[0][2]


# ─── The E2E fault switch ────────────────────────────────────────────────────
@pytest.fixture
def fault_switch(explore_on, monkeypatch):
    """The fault switch with all four locks open, nothing armed before or
    after the test."""
    explore_on.TOPICS_FAULT_SWITCH = True
    explore_on.ENV_TYPE = "local"
    explore_on.CLOUD_DEPLOYMENT = ""
    monkeypatch.setenv("ENV_TYPE", "test")
    keys = [f"{faults.KEY_PREFIX}:{name}" for name in faults.READS]
    cache.delete_many(keys)
    yield explore_on
    cache.delete_many(keys)


def test_an_armed_view_cannot_draw_while_the_others_draw(
    auth_client, observe_project, monkeypatch, fault_switch
):
    live(observe_project)
    spend = fake_view(monkeypatch, "spend")
    trends = fake_view(monkeypatch, "trends")
    faults.arm("explore", seconds=60, project_id=observe_project.id, view="spend")

    failed = read(auth_client, observe_project, "spend")
    drawn = read(auth_client, observe_project, "trends")

    # A failed calculation, not a failed request: the view says it could not
    # be drawn and offers Retry.
    assert failed.status_code == status.HTTP_200_OK, failed.content
    assert failed.json()["result"]["state"] == "cannot_draw"
    assert spend.calls == []
    assert drawn.status_code == status.HTTP_200_OK, drawn.content
    assert drawn.json()["result"]["state"] == "ok"
    assert drawn.json()["result"]["items"] == [{"topic_id": "t1", "sessions": 4}]
    assert len(trends.calls) == 1


# ─── Report sample (the bridge) ──────────────────────────────────────────────
def test_the_bridge_passes_the_run_and_its_window(
    auth_client, observe_project, monkeypatch
):
    run = report_run(
        observe_project, window=["2026-11-01T00:00:00Z", "2026-11-08T00:00:00Z"]
    )
    trends = fake_view(monkeypatch, "trends")

    # Topics is off: a report sample does not need it live.
    response = read(
        auth_client, observe_project, source="insights_report", run_id=str(run.id)
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    (call,) = trends.calls
    assert call["source"] == "insights_report"
    assert call["params"]["run"] == run
    assert call["params"]["run_id"] == str(run.id)
    assert call["window"] == (
        datetime(2026, 11, 1, tzinfo=UTC),
        datetime(2026, 11, 8, tzinfo=UTC),
    )


def test_the_bridge_hides_hurt_and_cannot_draw_moved(
    auth_client, observe_project, monkeypatch
):
    run = report_run(observe_project)
    hurt = fake_view(monkeypatch, "hurt")
    moved = fake_view(monkeypatch, "moved")
    bridge = {"source": "insights_report", "run_id": str(run.id)}

    hidden = read(auth_client, observe_project, "hurt", **bridge)
    blocked = read(auth_client, observe_project, "moved", **bridge)

    assert hidden.status_code == status.HTTP_200_OK, hidden.content
    assert hidden.json()["result"]["state"] == "bridge_unavailable"
    assert blocked.json()["result"]["state"] == "cannot_draw"
    assert blocked.json()["result"]["note"] == (
        "A report sample has no earlier week to compare."
    )
    assert hurt.calls == []
    assert moved.calls == []


# ─── Kept answers and the sweep's reads ahead ────────────────────────────────
def test_a_reopen_is_served_from_the_kept_answer(
    auth_client, observe_project, monkeypatch
):
    """A live answer is kept per request and data stamp: the same read again
    is served before the hub filters are resolved; an edit to the topics
    gives a new stamp, so it is read again."""
    live(observe_project)
    fixfirst = fake_view(monkeypatch, "fixfirst")
    scope = fake_scope(monkeypatch, found=["u1", "u2"])
    query = {
        "filters": json.dumps([ERRORED]),
        "start": "2026-12-13T05:00:00Z",
        "end": "2026-12-20T05:00:00Z",
    }

    first = read(auth_client, observe_project, "fixfirst", **query)
    again = read(auth_client, observe_project, "fixfirst", **query)

    assert first.status_code == again.status_code == status.HTTP_200_OK
    assert again.json()["result"] == first.json()["result"]
    assert len(fixfirst.calls) == 1
    assert len(scope.calls) == 1
    # Another window is another read.
    other = {**query, "end": "2026-12-20T06:00:00Z"}
    assert read(auth_client, observe_project, "fixfirst", **other).status_code == 200
    assert len(fixfirst.calls) == 2
    # A new topic changes the stamp.
    topic(observe_project, "Refund status")
    read(auth_client, observe_project, "fixfirst", **query)
    assert len(fixfirst.calls) == 3


def test_an_undrawn_answer_is_never_kept(auth_client, observe_project, monkeypatch):
    live(observe_project)
    evals = fake_view(monkeypatch, "evals", {"state": "cannot_draw", "items": []})
    read(auth_client, observe_project, "evals")
    read(auth_client, observe_project, "evals")
    assert len(evals.calls) == 2


def test_the_sweeps_reads_ahead_serve_the_landings_first_open(
    auth_client, observe_project, monkeypatch
):
    """The sweep reads each view as the landing opens it, over the window
    that ends on the next whole hour; the landing's first open of the hour
    is then served without reading the rows."""
    from tracer.services.topics.explore import ahead, hurt_snapshot

    config = live(observe_project)
    views = {
        name: fake_view(monkeypatch, name)
        for name in ("moved", "fixfirst", "silent", "evals", "spend", "hurt")
    }
    now = timezone.now()
    kept = ahead.warm(observe_project, config, now, deadline=time.monotonic() + 600)
    assert kept >= len(ahead.VIEWS)
    start, end = hurt_snapshot.windows_ahead(now, 7)[0]
    landing = {
        "lens": "want",
        "start": start.isoformat(),
        "end": end.isoformat(),
        "compare": "prev7",
    }
    reads_before = {name: len(view.calls) for name, view in views.items()}
    measure = views["moved"].calls[0]["measure_id"]
    for name, extra in (
        ("moved", {"measure": measure}),
        ("fixfirst", {}),
        ("silent", {"signal": "reasked"}),
        ("evals", {}),
        ("spend", {}),
        ("hurt", {"measure": measure, "grid": "1"}),
    ):
        response = read(auth_client, observe_project, name, **landing, **extra)
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json()["result"]["items"] == [{"topic_id": "t1", "sessions": 4}]
    assert {name: len(view.calls) for name, view in views.items()} == reads_before
    # A second warm reads nothing again.
    again = ahead.warm(observe_project, config, now, deadline=time.monotonic() + 600)
    assert again == 0


def test_the_reads_ahead_read_each_groupings_rows_and_cards(
    observe_project, monkeypatch
):
    """The landing's rows and change cards for the hour's window, per
    grouping and its default measure, What users want first."""
    from tracer.services.topics import analytics, changes
    from tracer.services.topics.explore import ahead, hurt_snapshot

    config = live(observe_project)
    for name in ("moved", "fixfirst", "silent", "evals", "spend", "hurt"):
        fake_view(monkeypatch, name)
    asked = []

    def overview(project, lens, **kwargs):
        asked.append(("overview", lens, kwargs))
        return {}

    def cards(project, lens, **kwargs):
        asked.append(("changes", lens, kwargs))
        raise analytics.CompareError("unknown_compare")

    monkeypatch.setattr(analytics, "overview", overview)
    monkeypatch.setattr(changes, "cards", cards)
    now = timezone.now()
    ahead.warm(observe_project, config, now, deadline=time.monotonic() + 600)
    window = hurt_snapshot.windows_ahead(now, 7)[0]
    first = [(kind, lens) for kind, lens, _ in asked[:2]]
    assert first == [("overview", "want"), ("changes", "want")]
    _, _, kwargs = asked[0]
    assert kwargs["window"] == window
    assert kwargs["compare"] == "prev7"
    assert kwargs["unit_ids"] is None
    assert kwargs["filters"] == []
    # A failed read never stops the others.
    assert {lens for _, lens, _ in asked} >= {"want", "short"}


def test_the_reads_ahead_read_the_feel_pictures_requests(observe_project, monkeypatch):
    """How users feel draws the requests by frustrated share; its first open
    read them on request (4 s on the demo), so the sweep reads them too,
    even when that grouping's cards fail."""
    from tracer.services.topics import analytics, changes
    from tracer.services.topics.explore import ahead

    config = live(observe_project)
    for name in ("moved", "fixfirst", "silent", "evals", "spend", "hurt"):
        fake_view(monkeypatch, name)
    asked = []

    def overview(project, lens, **kwargs):
        asked.append((lens, kwargs["measure_id"], kwargs["sort"]))
        return {}

    def cards(project, lens, **kwargs):
        raise analytics.CompareError("unknown_compare")

    monkeypatch.setattr(analytics, "overview", overview)
    monkeypatch.setattr(changes, "cards", cards)
    monkeypatch.setattr(ahead, "lenses", lambda config: ["want", "feel"])
    ahead.warm(observe_project, config, timezone.now(), deadline=time.monotonic() + 600)
    assert ("want", "frustrated_share", "measure") in asked
    # Only beside How users feel.
    assert asked.count(("want", "frustrated_share", "measure")) == len(
        [entry for entry in asked if entry[0] == "feel"]
    )


def test_the_reads_ahead_read_the_rows_by_the_slow_measures(
    observe_project, monkeypatch
):
    """A first pick of Cost per session in a new hour read the rows for
    12.6 s on the quiet demo stack: the sweep reads a grouping's rows by
    each slow measure its Measure menu offers, after its own rows."""
    from tracer.services.topics import analytics, changes, measures
    from tracer.services.topics.explore import ahead

    config = live(observe_project)
    for name in ("moved", "fixfirst", "silent", "evals", "spend", "hurt"):
        fake_view(monkeypatch, name)
    asked = []

    def overview(project, lens, **kwargs):
        asked.append((lens, kwargs["measure_id"], kwargs["window"]))
        return {}

    monkeypatch.setattr(analytics, "overview", overview)
    monkeypatch.setattr(changes, "cards", lambda project, lens, **kwargs: {})
    monkeypatch.setattr(ahead, "lenses", lambda config: ["want", "feel"])
    offered = {
        "default": "resolution_rate",
        "groups": [
            {
                "id": "builtin",
                "items": [{"id": "resolution_rate"}, {"id": "cost_per_session"}],
            }
        ],
    }
    monkeypatch.setattr(measures, "catalog", lambda project, lens: offered)
    ahead.warm(observe_project, config, timezone.now(), deadline=time.monotonic() + 600)
    read = [(lens, measure) for lens, measure, _ in asked]
    assert ("want", "cost_per_session") in read
    assert read.index(("want", "resolution_rate")) < read.index(
        ("want", "cost_per_session")
    )
    # Latency p95 is not on this menu, and the rows by the default measure
    # are read once per window.
    assert ("want", "latency_p95") not in read
    assert read.count(("want", "resolution_rate")) == len(
        {window for _, _, window in asked}
    )
    # How users feel's picture offers only the feelings' shares.
    assert ("feel", "cost_per_session") not in read


def test_the_reads_ahead_stop_short_of_the_deadline(observe_project, monkeypatch):
    from tracer.services.topics.explore import ahead

    config = live(observe_project)
    moved = fake_view(monkeypatch, "moved")
    soon = time.monotonic() + ahead.MIN_LEFT_S - 1
    assert ahead.warm(observe_project, config, timezone.now(), deadline=soon) == 0
    assert moved.calls == []
