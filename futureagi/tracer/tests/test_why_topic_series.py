"""Topic explanations must never fall back to another topic or a project total."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.insights import InsightConfig, InsightRun, InsightUnit
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import WhyExplanation
from tracer.services.why import events, explanations, gate, lanes, topic_series
from tracer.views import why

URL = "/tracer/why/explanations/"
DAY = datetime(2025, 8, 1, tzinfo=UTC)
END = DAY + timedelta(days=14)
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def enabled(monkeypatch, settings):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    settings.TOPICS_LIVE = settings.TOPICS_TAB = settings.TOPICS_EXPLORE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    monkeypatch.setattr(why, "_start", lambda row: None)
    monkeypatch.setattr(why, "_spend", lambda org: True)


def _saved(project):
    common = {
        "project": project,
        "workspace_id": project.workspace_id,
        "organization_id": project.organization_id,
        "unit": "sessions",
    }
    config = InsightConfig.no_workspace_objects.create(
        **common, name="Support", lens="usage", question="What are users asking?"
    )
    run = InsightRun.no_workspace_objects.create(
        **common,
        config=config,
        settings={"lens": "usage"},
        status="completed",
        result={"categories": [{"id": "a", "name": "Refunds"}]},
    )
    units = []
    for i in range(14):
        for key in ("a", "b"):
            units.append(
                InsightUnit(
                    run=run,
                    unit_id=str(uuid4()),
                    time=DAY + timedelta(days=i),
                    status="done",
                    included=True,
                    category_id=key,
                    facets={
                        "outcome": "resolved" if i < 7 and key == "a" else "unresolved",
                        "attributes": {"prompt_version": "v1" if i < 7 else "v2"},
                    },
                )
            )
    InsightUnit.objects.bulk_create(units)
    return run


def _request(project, topic_id, run_id=None):
    metric = {
        "type": topic_series.TYPE,
        "id": "resolution_rate",
        "topic_id": str(topic_id),
        "lens": "want",
    }
    if run_id:
        metric["run_id"] = str(run_id)
    return {
        "project_id": str(project.id),
        "metric": metric,
        "bucket": "day",
        "start": DAY.isoformat(),
        "end": END.isoformat(),
    }


def test_report_uses_selected_units_across_workflow(
    auth_client, observe_project, monkeypatch, settings
):
    # A saved report can be investigated without a live assignment pipeline
    # or the cross-project Instant eval feed.
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = settings.TOPICS_TAB = settings.TOPICS_LIVE = False
    run = _saved(observe_project)
    body = _request(observe_project, "a", run.pk)
    response = auth_client.post(URL, body, format="json")
    assert response.status_code == 200, response.data
    explanation_id = response.json()["result"]["id"]
    repeat = auth_client.post(URL, body, format="json")
    assert repeat.json()["result"]["id"] == explanation_id
    monkeypatch.setattr(
        events, "collect", lambda *_: {"events": [], "sources": lanes.source_states({})}
    )
    monkeypatch.setattr(
        explanations, "_compare", lambda: pytest.fail("whole project read")
    )
    monkeypatch.setattr(
        explanations, "_decompose", lambda: pytest.fail("whole project split")
    )
    for stage in (
        explanations.read_series,
        explanations.collect_events,
        explanations.compare_candidates,
        explanations.split_change,
        explanations.decide,
        explanations.summarise_behaviour,
        explanations.save,
    ):
        stage(explanation_id)
    saved = WhyExplanation.no_workspace_objects.get(pk=explanation_id)
    assert saved.status == "completed"
    assert saved.request["scope"]["name"] == "Refunds"
    points = saved.result["series"]["points"]
    assert [p["value"] for p in points] == [100] * 7 + [0] * 7
    assert all(p["n"] == 1 for p in points)
    assert saved.result["topic_evidence"][0]["key"] == "prompt_version"
    assert saved.result["comparisons"] == {}
    assert saved.result["decompose"]["split"] is None


def test_enabling_the_hub_does_not_enable_topic_investigations(
    auth_client, observe_project, settings
):
    settings.CLOUD_DEPLOYMENT = ""
    settings.INSIGHTS_HUB = True
    settings.TOPICS_EXPLORE = False
    run = _saved(observe_project)
    body = _request(observe_project, "a", run.pk)
    assert auth_client.post(URL, body, format="json").status_code == 404
    assert not WhyExplanation.no_workspace_objects.filter(
        project=observe_project
    ).exists()


def test_invalid_scopes_are_refused(auth_client, observe_project):
    run = _saved(observe_project)
    for metric in (
        {**_request(observe_project, "b", run.pk)["metric"]},
        {**_request(observe_project, "a", uuid4())["metric"]},
        {**_request(observe_project, "a", run.pk)["metric"], "lens": "short"},
        {**_request(observe_project, "a", run.pk)["metric"], "id": "cost"},
        {
            **_request(observe_project, "a", run.pk)["metric"],
            "type": "system_metric",
            "id": "error_rate",
        },
    ):
        body = {**_request(observe_project, "a", run.pk), "metric": metric}
        assert auth_client.post(URL, body, format="json").status_code in (400, 404)
    assert not WhyExplanation.no_workspace_objects.filter(
        project=observe_project
    ).exists()


def test_live_aggregate_excludes_other_topics_and_missing_buckets(observe_project):
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    top, other = [
        Topic.no_workspace_objects.create(project=project, lens="want", name=name)
        for name in ("Refunds", "Charges")
    ]
    for i, kind in enumerate((top, top, other)):
        unit_id = str(uuid4())
        fact = TopicSessionFact.no_workspace_objects.create(
            project=project,
            unit_id=unit_id,
            started_at=DAY,
            outcome="resolved" if i == 0 else "unresolved",
        )
        TopicAssignment.no_workspace_objects.create(
            project=project,
            lens="want",
            fact=fact,
            unit_id=unit_id,
            started_at=DAY,
            topic=kind,
        )
    metric = topic_series.resolve(project, _request(project, top.pk)["metric"])
    assert metric["name"] == "Refunds"
    assert topic_series.build(project, metric, DAY, END, "day") == {
        "unit": "%",
        "points": [{"t": DAY, "value": 50, "n": 2}],
    }
    assert not topic_series.evidence(project, metric, DAY, END)
    assert topic_series.resolve(project, {**metric, "lens": "short"}) is None
    Topic.no_workspace_objects.filter(pk=top.pk).update(status="hidden")
    assert topic_series.resolve(project, metric) is None
