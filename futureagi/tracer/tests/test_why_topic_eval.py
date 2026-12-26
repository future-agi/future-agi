"""A selected live topic keeps its eval, output type and cohort through Why."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.topics import TopicAssignment, TopicSessionFact
from tracer.models.why import RESCORE_CONFIG_KEY, WhyExplanation
from tracer.services.why import explanations, pairs, topic_series
from tracer.tests._topics import live, topic
from tracer.tests.test_why_topic_series import DAY, END, URL, _request
from tracer.tests.test_why_topic_series import enabled as enabled

pytestmark = pytest.mark.django_db


@pytest.fixture
def scene(observe_project, eval_template):
    live(observe_project)
    subject = topic(observe_project, "Booking changes")
    eval_template.config = {"output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    check = CustomEvalConfig.objects.create(
        name="Was it saved?", project=observe_project, eval_template=eval_template
    )
    request = _request(observe_project, subject.pk)
    request["metric"]["id"] = f"eval:{check.pk}"
    return SimpleNamespace(
        project=observe_project,
        template=eval_template,
        subject=subject,
        check=check,
        request=request,
        metric=request["metric"],
    )


def fact(scene, entry, version="p1", subject=None):
    unit = str(uuid4())
    reading = TopicSessionFact.no_workspace_objects.create(
        project=scene.project,
        unit_id=unit,
        started_at=DAY,
        evals={str(scene.check.pk): entry},
        attrs={"prompt_version": version},
    )
    TopicAssignment.no_workspace_objects.create(
        project=scene.project,
        unit_id=unit,
        fact=reading,
        lens="want",
        topic=subject or scene.subject,
        started_at=DAY,
    )
    return unit


@pytest.mark.parametrize(
    "output,reverse,direction",
    [("Pass/Fail", False, True), ("Pass/Fail", True, None), ("score", False, None)],
)
def test_submit_and_revalidate_eval(scene, auth_client, output, reverse, direction):
    scene.template.config = {"output": output, "reverse_output": reverse}
    scene.template.save(update_fields=["config"])
    response = auth_client.post(URL, scene.request, format="json")
    assert response.status_code == 200, response.content
    row = WhyExplanation.no_workspace_objects.get(pk=response.json()["result"]["id"])
    metric = row.request["metric"]
    assert metric["id"] == scene.metric["id"]
    assert metric["measure_label"] == "Eval · Was it saved?"
    assert metric["output"] == ("SCORE" if output == "score" else "PASS_FAIL")
    assert bool(metric.get("reverse_output")) == reverse
    assert metric["higher_is_better"] is direction
    assert (metric["higher_is_better"] is True) == pairs.flips_on_pass(metric)
    assert explanations._metric_readable(row)
    scene.template.config = {"output": output, "reverse_output": not reverse}
    scene.template.save(update_fields=["config"])
    assert not explanations._metric_readable(row)
    scene.template.config = {"output": "Pass/Fail" if output == "score" else "score"}
    scene.template.save(update_fields=["config"])
    assert not explanations._metric_readable(row)


@pytest.mark.parametrize(
    "form", ["foreign", "rescore", "deleted", "template_deleted", "choices", "bad"]
)
def test_invalid_eval_never_starts_or_rechecks(scene, auth_client, project, form):
    frozen = topic_series.resolve(scene.project, scene.metric)
    if form == "foreign":
        scene.check.project = project
        scene.check.save(update_fields=["project"])
    elif form == "rescore":
        scene.check.config = {RESCORE_CONFIG_KEY: True}
        scene.check.save(update_fields=["config"])
    elif form == "deleted":
        CustomEvalConfig.no_workspace_objects.filter(pk=scene.check.pk).update(
            deleted=True
        )
    elif form == "template_deleted":
        type(scene.template).no_workspace_objects.filter(pk=scene.template.pk).update(
            deleted=True
        )
    else:
        scene.template.config = {"output": form}
        scene.template.save(update_fields=["config"])
    assert topic_series.resolve(scene.project, frozen) is None
    response = auth_client.post(URL, scene.request, format="json")
    assert response.status_code == 404
    assert not WhyExplanation.no_workspace_objects.filter(
        project=scene.project
    ).exists()


def test_sampled_topic_cannot_ask_for_a_live_eval(scene):
    assert (
        topic_series.resolve(scene.project, {**scene.metric, "run_id": str(uuid4())})
        is None
    )
    assert (
        topic_series.resolve(scene.project, {**scene.metric, "id": "eval:not-a-uuid"})
        is None
    )


@pytest.mark.parametrize(
    "output,expected,observed", [("Pass/Fail", 50.0, 10), ("score", 75.0, 5)]
)
def test_mixed_values_never_switch_measure_or_denominator(
    scene, output, expected, observed
):
    scene.template.config = {"output": output}
    scene.template.save(update_fields=["config"])
    metric = topic_series.resolve(scene.project, scene.metric)
    for _ in range(5):
        fact(scene, {"passed": True, "score": 0.75})
        fact(scene, {"passed": False}, "p2")
        fact(scene, {"score": 90, "passed": "yes"}, "p2")
        fact(scene, {"score": True}, "p2")
        fact(scene, {}, "p3")
    fact(scene, {"passed": False, "score": 0.0}, subject=topic(scene.project, "Cancel"))
    assert topic_series.build(scene.project, metric, DAY, END, "day") == {
        "unit": "%",
        "points": [{"t": DAY, "value": expected, "n": observed}],
    }
    values = topic_series.evidence(scene.project, metric, DAY, END)
    if output == "score":
        assert not values  # Only one prompt cohort has valid scores.
    else:
        assert {g["label"]: (g["value"], g["n"]) for g in values[0]["groups"]} == {
            "p1": (100.0, 5),
            "p2": (0.0, 5),
        }
    evals = {str(scene.check.pk): {"passed": False, "score": 0.75}}
    assert topic_series.eval_reading(metric, evals) == (
        0.75 if output == "score" else 0.0
    )
    assert (
        topic_series.eval_reading(metric, {str(scene.check.pk): {"score": 90}}) is None
    )


def test_filtered_evidence_cannot_silently_expand(scene, monkeypatch):
    one = fact(scene, {"passed": False})
    fact(scene, {"passed": True})
    filters = [{"column_id": "session_id"}]
    metric = {
        **topic_series.resolve(scene.project, scene.metric),
        "topic_filters": filters,
    }

    def matches(pid, unit, selected, window, *, limit):
        assert (pid, unit) == (str(scene.project.pk), "sessions")
        assert selected == filters and window == (DAY, END) and limit == 50_001
        return {one}

    monkeypatch.setattr(topic_series.scope, "matching_unit_ids", matches)
    assert topic_series.build(scene.project, metric, DAY, END, "hour")["points"] == [
        {"t": DAY, "value": 0.0, "n": 1}
    ]
    monkeypatch.setattr(topic_series.scope, "matching_unit_ids", lambda *a, **kw: set())
    assert topic_series.build(scene.project, metric, DAY, END, "day")["points"] == []
    for resolved in (None, range(50_001)):
        monkeypatch.setattr(
            topic_series.scope, "matching_unit_ids", lambda *a, ids=resolved, **kw: ids
        )
        with pytest.raises(ValueError, match="filtered topic"):
            topic_series.build(scene.project, metric, DAY, END, "day")


def test_filtered_eval_api_keeps_private_filters_out_of_shared_payload(
    scene, auth_client, monkeypatch
):
    import json

    one = fact(scene, {"passed": False})
    fact(scene, {"passed": True})
    rows = [
        {
            "column_id": "session_id",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "equals",
                "filter_value": one,
            },
        }
    ]
    body = {**scene.request, "topic_filters": rows}
    response = auth_client.post(URL, body, format="json")
    assert response.status_code == 200, response.content
    pk = response.json()["result"]["id"]
    row = WhyExplanation.no_workspace_objects.get(pk=pk)
    assert (
        row.request["scope"]["topic_filters"][0]["filter_config"]["filter_value"] == one
    )
    monkeypatch.setattr(topic_series.scope, "matching_unit_ids", lambda *a, **kw: {one})
    explanations.read_series(str(pk), now=END)
    row.refresh_from_db()
    assert [(p["n"], p["value"]) for p in row.result["series"]["points"]] == [(1, 0)]
    detail = auth_client.get(f"{URL}{pk}/").json()["result"]
    assert one not in json.dumps(detail)
    assert detail["request"]["scope"]["filter_count"] == 1
    second = auth_client.post(URL, scene.request, format="json")
    assert second.json()["result"]["id"] != str(pk)
    for invalid in (
        {**body, "metric": {"type": "system_metric", "id": "error_rate"}},
        {**body, "topic_filters": []},
        {**body, "metric": {**scene.metric, "run_id": str(uuid4())}},
    ):
        assert auth_client.post(URL, invalid, format="json").status_code == 400
