"""Topics' rate for Ask: GET /tracer/topics/rate/ (E37).

It needs the Topics entitlement (402 without it) and answers 404 while
Topics is off or the project is not the caller's. Viewers read it. Live
Topics reads its stored readings of the sessions that started in the window
(one topic's, a merged topic reading as its target); without live Topics a
built-in lens reads its newest finished Insights report; without either
every number is null. Shares carry a 95% Wilson margin; other measures none.
"""

from __future__ import annotations

import json
import math
from datetime import timedelta
from importlib import import_module

import pytest
from django.conf import settings as django_settings
from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import path
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.topics import TopicStatus
from tracer.serializers.topics_rate import TopicsRateSerializer
from tracer.tests import _topics
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.rate import TopicsRateView

RATE = "/tracer/topics/rate/"
NULLS = {"value": None, "n": 0, "margin95": None, "source": None}

# The route on its own, ahead of the app's routes (sign-in included), so
# these tests don't wait for it to be wired into tracer/urls.py.
urlpatterns = [
    path(RATE.lstrip("/"), TopicsRateView.as_view()),
    *import_module(django_settings.ROOT_URLCONF).urlpatterns,
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings):
    """Licensed (Topics bills and is licensed as part of Insights), on a
    self-hosted install with Topics switched on."""
    enterprise("topics", "insights")
    settings.CLOUD_DEPLOYMENT = ""
    settings.TOPICS_TAB = True
    return settings


def get(client, project, **params):
    return client.get(RATE, {"project_id": str(project.id), **params})


def result(response) -> dict:
    assert response.status_code == status.HTTP_200_OK, response.content
    return response.json()["result"]


def wilson_half(k: int, n: int, z: float = 1.96) -> float:
    p = k / n
    denominator = 1 + z * z / n
    return z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denominator


def fact(project, unit_id, outcome, started_at, **extra):
    from tracer.models.topics import TopicSessionFact

    fields = {
        "user_id": "",
        "last_seen_at": started_at,
        "summary": "",
        "lens_readings": {},
        "sentiment": None,
        "feeling": "",
        "failure_present": outcome != "resolved",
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
        "reads": 1,
        "read_at": started_at,
        **extra,
    }
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        started_at=started_at,
        outcome=outcome,
        **fields,
    )


def assign(project, reading, topic, lens="want"):
    from tracer.models.topics import TopicAssignment

    return TopicAssignment.objects.create(
        project=project,
        lens=lens,
        fact=reading,
        unit_id=reading.unit_id,
        started_at=reading.started_at,
        topic=topic,
        distance=0.1,
        assigned_by="centroid",
        taxonomy_version=1,
    )


def report(project, organization, workspace, categories, **options):
    """A session report with its kept units: {category id: [outcomes]}."""
    config = InsightConfig.objects.create(
        project=project,
        organization=organization,
        workspace=workspace,
        name="What users want",
        unit=options.get("unit", "sessions"),
        lens=options.get("lens", "usage"),
        question="What are users trying to do?",
    )
    run = InsightRun.objects.create(
        config=config,
        project=project,
        organization=organization,
        workspace=workspace,
        unit=options.get("unit", "sessions"),
        status=options.get("status", "completed"),
        finished_at=options.get("finished_at", timezone.now()),
    )
    count = 0
    for category, outcomes in categories.items():
        for outcome in outcomes:
            InsightUnit.objects.create(
                run=run,
                unit_id=f"{run.id}-{count}",
                status="done",
                included=True,
                facets={"outcome": outcome},
                category_id=category,
            )
            count += 1
    return run


# ─── Licence, switch and scope ───────────────────────────────────────────────
def test_the_rate_needs_the_entitlement(auth_client, observe_project):
    enterprise()
    response = get(auth_client, observe_project)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED


def test_the_rate_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on
):
    topics_on.TOPICS_TAB = False
    response = get(auth_client, observe_project)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_projects_of_another_organization_or_workspace_are_not_found(
    auth_client, organization, user
):
    elsewhere = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere):
        hidden = _topics.elsewhere(org, user)
        response = get(auth_client, hidden)
        assert response.status_code == status.HTTP_404_NOT_FOUND


def test_a_viewer_reads_the_rate(organization, workspace, observe_project):
    viewer = _topics.viewer(organization, workspace)
    response = get(viewer, observe_project)
    assert response.status_code == status.HTTP_200_OK, response.content


# ─── Nothing to read ─────────────────────────────────────────────────────────
def test_without_topics_or_a_report_every_number_is_null(auth_client, observe_project):
    rate = result(get(auth_client, observe_project))
    assert rate == NULLS
    assert TopicsRateSerializer(data=rate).is_valid()


# ─── Live Topics ─────────────────────────────────────────────────────────────
def test_live_topics_reads_the_sessions_of_the_window(auth_client, observe_project):
    _topics.live(observe_project)
    now = timezone.now()
    inside = now - timedelta(days=2)
    outcomes = ["resolved"] * 7 + ["escalated"] * 2 + ["unclear"]
    for index, outcome in enumerate(outcomes):
        fact(observe_project, f"s{index}", outcome, inside)
    # Outside the window: never counted.
    fact(observe_project, "before", "unresolved", now - timedelta(days=20))

    rate = result(
        get(
            auth_client,
            observe_project,
            start=(now - timedelta(days=7)).isoformat(),
            end=now.isoformat(),
        )
    )
    assert rate["source"] == "live"
    assert rate["n"] == 10
    assert rate["value"] == pytest.approx(0.7)
    assert rate["margin95"] == pytest.approx(wilson_half(7, 10), abs=1e-4)
    assert TopicsRateSerializer(data=rate).is_valid()

    # The window left out is the past week.
    assert result(get(auth_client, observe_project)) == rate


def test_asks_resolution_counts_a_handover_the_user_asked_for(
    auth_client, observe_project
):
    """Ask's "did it resolve?" counts a handover the user asked for as Yes;
    the rate beside it counts it as resolved too, and only that one."""
    _topics.live(observe_project)
    now = timezone.now()
    inside = now - timedelta(days=2)
    asked = {"signals": {"asked_human": 1}}
    for index in range(6):
        fact(observe_project, f"r{index}", "resolved", inside)
    fact(observe_project, "h1", "escalated", inside, **asked)
    fact(observe_project, "h2", "escalated", inside, **asked)
    # Handed over without being asked, and left unresolved: not served.
    fact(observe_project, "e1", "escalated", inside)
    fact(observe_project, "u1", "unresolved", inside, **asked)
    window = {
        "start": (now - timedelta(days=7)).isoformat(),
        "end": now.isoformat(),
    }

    rate = result(get(auth_client, observe_project, measure="ask_resolution", **window))
    assert rate["n"] == 10
    assert rate["value"] == pytest.approx(0.8)
    assert rate["margin95"] == pytest.approx(wilson_half(8, 10), abs=1e-4)
    assert TopicsRateSerializer(data=rate).is_valid()
    # The resolution rate itself is unchanged.
    plain = result(get(auth_client, observe_project, **window))
    assert plain["value"] == pytest.approx(0.6)


def test_a_topic_narrows_to_its_sessions_and_a_merged_topic_reads_its_target(
    auth_client, observe_project
):
    _topics.live(observe_project)
    at = timezone.now() - timedelta(days=1)
    target = _topics.topic(observe_project, "Refunds")
    merged = _topics.topic(
        observe_project,
        "Refund status",
        status=TopicStatus.MERGED,
        merged_into=target,
    )
    other = _topics.topic(observe_project, "Billing")
    outcomes = ["resolved", "resolved", "resolved", "unresolved", "resolved"]
    readings = [
        fact(observe_project, f"s{index}", outcome, at)
        for index, outcome in enumerate(outcomes)
    ]
    for reading in readings[:4]:
        assign(observe_project, reading, target)
    assign(observe_project, readings[4], other)

    narrowed = result(get(auth_client, observe_project, topic_id=str(target.id)))
    assert narrowed["source"] == "live"
    assert narrowed["n"] == 4
    assert narrowed["value"] == pytest.approx(0.75)
    followed = result(get(auth_client, observe_project, topic_id=str(merged.id)))
    assert followed == narrowed


@pytest.mark.parametrize(
    "topic_id", ["not-a-uuid", "00000000-0000-4000-8000-000000000000"]
)
def test_an_unknown_topic_is_not_found_on_live_topics(
    auth_client, observe_project, topic_id
):
    _topics.live(observe_project)
    response = get(auth_client, observe_project, topic_id=topic_id)
    assert response.status_code == status.HTTP_404_NOT_FOUND


def test_a_topic_of_another_lens_is_not_found(auth_client, observe_project):
    _topics.live(observe_project)
    short = _topics.topic(observe_project, "Said done but failed", lens="short")
    response = get(auth_client, observe_project, topic_id=str(short.id))
    assert response.status_code == status.HTTP_404_NOT_FOUND
    shown = get(auth_client, observe_project, topic_id=str(short.id), lens="short")
    assert shown.status_code == status.HTTP_200_OK, shown.content


def test_a_measure_that_is_not_a_share_has_no_margin(auth_client, observe_project):
    _topics.live(observe_project)
    at = timezone.now() - timedelta(days=1)
    for index in range(3):
        fact(observe_project, f"s{index}", "resolved", at)
    rate = result(get(auth_client, observe_project, measure="cost_per_session"))
    assert rate["n"] == 3
    assert rate["margin95"] is None


# ─── The report bridge ───────────────────────────────────────────────────────
def test_without_live_topics_the_newest_report_answers(
    auth_client, observe_project, organization, workspace
):
    now = timezone.now()
    report(
        observe_project,
        organization,
        workspace,
        {"c1": ["resolved", "resolved"], "c2": ["resolved"]},
        finished_at=now - timedelta(days=3),
    )
    newest = report(
        observe_project,
        organization,
        workspace,
        {
            "c1": ["resolved", "unresolved", "unresolved", "abandoned"],
            "c2": ["resolved", "resolved"],
        },
        finished_at=now - timedelta(hours=1),
    )
    # Units the run dropped or couldn't read are not counted.
    InsightUnit.objects.create(
        run=newest,
        unit_id="dropped",
        status="done",
        included=False,
        facets={"outcome": "resolved"},
        category_id="c1",
    )
    InsightUnit.objects.create(
        run=newest,
        unit_id="failed",
        status="failed",
        included=True,
        facets={"outcome": "resolved"},
        category_id="c1",
    )
    # A run still going, and another lens's report, are not read.
    report(
        observe_project,
        organization,
        workspace,
        {"c9": ["resolved"] * 5},
        status="running",
        finished_at=None,
    )
    report(
        observe_project,
        organization,
        workspace,
        {"c9": ["unresolved"] * 5},
        lens="failures",
    )

    rate = result(get(auth_client, observe_project))
    assert rate["source"] == "insights_report"
    assert rate["n"] == 6
    assert rate["value"] == pytest.approx(0.5)
    assert rate["margin95"] == pytest.approx(wilson_half(3, 6), abs=1e-4)

    # A topic on the bridge is a report category.
    category = result(get(auth_client, observe_project, topic_id="c1"))
    assert category["source"] == "insights_report"
    assert category["n"] == 4
    assert category["value"] == pytest.approx(0.25)

    ended_badly = result(get(auth_client, observe_project, measure="ended_badly"))
    assert ended_badly["value"] == pytest.approx(0.5)

    # The report holds outcomes only: other measures have no value.
    cost = result(get(auth_client, observe_project, measure="cost_per_session"))
    assert cost["value"] is None and cost["margin95"] is None

    # A custom lens has no report to read.
    assert result(get(auth_client, observe_project, lens="refund-reason")) == NULLS


# ─── The window ──────────────────────────────────────────────────────────────
def test_a_window_runs_forwards_and_may_be_any_length(auth_client, observe_project):
    now = timezone.now()
    backwards = get(
        auth_client,
        observe_project,
        start=now.isoformat(),
        end=(now - timedelta(hours=1)).isoformat(),
    )
    assert backwards.status_code == status.HTTP_400_BAD_REQUEST
    assert "Start must be before end." in backwards.content.decode()

    for days in (365, 730):
        long = get(
            auth_client,
            observe_project,
            start=(now - timedelta(days=days)).isoformat(),
            end=now.isoformat(),
        )
        assert long.status_code == status.HTTP_200_OK, long.content


def test_live_topics_reads_a_window_longer_than_a_quarter(auth_client, observe_project):
    _topics.live(observe_project)
    now = timezone.now()
    fact(observe_project, "recent", "resolved", now - timedelta(days=2))
    fact(observe_project, "old", "unresolved", now - timedelta(days=200))

    year = result(
        get(
            auth_client,
            observe_project,
            start=(now - timedelta(days=365)).isoformat(),
            end=now.isoformat(),
        )
    )
    assert year["source"] == "live"
    assert year["n"] == 2
    assert year["value"] == pytest.approx(0.5)

    month = result(
        get(
            auth_client,
            observe_project,
            start=(now - timedelta(days=30)).isoformat(),
            end=now.isoformat(),
        )
    )
    assert month["n"] == 1


def test_the_report_answers_a_long_window(
    auth_client, observe_project, organization, workspace
):
    now = timezone.now()
    report(
        observe_project,
        organization,
        workspace,
        {"c1": ["resolved", "unresolved"]},
        finished_at=now - timedelta(hours=1),
    )
    rate = result(
        get(
            auth_client,
            observe_project,
            start=(now - timedelta(days=180)).isoformat(),
            end=now.isoformat(),
        )
    )
    assert rate["source"] == "insights_report"
    assert rate["n"] == 2


def test_a_long_window_reads_with_as_many_queries_as_a_week(
    auth_client, observe_project
):
    _topics.live(observe_project)
    now = timezone.now()
    topic = _topics.topic(observe_project, "Refunds")
    for index, days in enumerate((2, 200, 600)):
        reading = fact(
            observe_project, f"s{index}", "resolved", now - timedelta(days=days)
        )
        assign(observe_project, reading, topic)

    def queries(days: int, **params) -> int:
        cache.clear()
        with CaptureQueriesContext(connection) as captured:
            response = get(
                auth_client,
                observe_project,
                start=(now - timedelta(days=days)).isoformat(),
                end=now.isoformat(),
                **params,
            )
        assert response.status_code == status.HTTP_200_OK, response.content
        return len(captured)

    # Warm up anything a first request loads once.
    queries(1)
    for params in ({}, {"topic_id": str(topic.id)}):
        assert queries(730, **params) == queries(7, **params)


def test_a_lens_id_must_be_an_id(auth_client, observe_project):
    response = get(auth_client, observe_project, lens="Refund Reason")
    assert response.status_code == status.HTTP_400_BAD_REQUEST


# ─── Contract ────────────────────────────────────────────────────────────────
def test_the_route_is_documented():
    from drf_yasg import openapi
    from drf_yasg.generators import OpenAPISchemaGenerator

    schema = OpenAPISchemaGenerator(
        info=openapi.Info(title="Topics rate contract", default_version="v1"),
        patterns=[path(RATE.lstrip("/"), TopicsRateView.as_view())],
    ).get_schema(public=True)
    base = schema.get("basePath", "").rstrip("/")
    paths = {base + key: value for key, value in schema["paths"].items()}
    rate = paths[RATE]
    assert set(rate) >= {"get"}
    names = {parameter["name"] for parameter in rate["get"]["parameters"]}
    assert {"project_id", "lens", "topic_id", "measure", "start", "end"} <= names
    assert {"200", "400", "402", "403", "404"} <= set(rate["get"]["responses"])
    assert "TopicsRateResponse" in json.dumps(rate["get"]["responses"]["200"])
