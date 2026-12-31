"""A topic's measure explained by a release and by its own eval's change.

A release (the agent lane) splits a topic's sessions by the release each
ran (``service_version``), so a topic's drop that follows a release names
the release as its cause, with what else moved; a note marked by hand is
not compared. A topic's sessions read by one of the project's evals take
that eval's new version as the verdict when nothing measured explains the
change."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import WhyExplanation
from tracer.services.trajectdb.errors import TrajectDbConnectionError
from tracer.services.why import (
    change_points,
    events,
    explain,
    explanations,
    lanes,
    topic_compare,
    topic_series,
)
from tracer.services.why.collectors import agent

pytestmark = pytest.mark.django_db

DAY = datetime(2026, 11, 1, tzinfo=UTC)
DAYS = 14
ONSET = DAY + timedelta(days=7)
LANDED = ONSET - timedelta(minutes=1)
END = DAY + timedelta(days=DAYS)
PER_DAY = 40


def _fact(project, topic, at, outcome, attrs, evals=None, cost=0.01):
    unit_id = str(uuid4())
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=unit_id,
        started_at=at,
        outcome=outcome,
        attrs=attrs,
        evals=evals or {},
        metrics={"cost_usd": cost},
    )
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        started_at=at,
        topic=topic,
    )


@pytest.fixture
def release_story(observe_project):
    """A topic that resolves nine in ten until release 1.9 reaches three in
    four of its sessions on day 7: those resolve half the time, the rest on
    1.8 still nine in ten."""
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    topic = Topic.no_workspace_objects.create(
        project=project, lens="want", name="Upgrade a dependency"
    )
    for day in range(DAYS):
        for i in range(PER_DAY):
            at = DAY + timedelta(days=day, minutes=10 + i)
            on_new = day >= 7 and i < 30
            resolved = i % 2 == 0 if on_new else i % 10 != 0
            attrs = {
                "service_version": "Agent 1.9" if on_new else "Agent 1.8",
                "model": "gpt-5.1-codex" if i % 4 < 2 else "claude-sonnet-5-5",
            }
            outcome = "resolved" if resolved else "unresolved"
            _fact(project, topic, at, outcome, attrs, cost=0.02 if on_new else 0.01)
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(topic.pk),
            "lens": "want",
        },
    )
    return {"project": project, "metric": metric}


def _release(origin=agent.FROM_MARKERS, label="Agent 1.9", ref="m-1"):
    return lanes.event("agent", f"{label}:abcd", LANDED, label, origin, ref=ref)


def _stored(project, metric, events, claimed):
    points = topic_series.build(project, metric, DAY, END, "day")["points"]
    change = change_points.split_at(points, ONSET, same_weekday=False)
    assert change["onset"] is not None
    asked = explanations.request_for(
        metric, f"{metric['name']} · {metric['measure_label']}", DAY, END, "day"
    )
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=asked,
        result=explanations.plain(
            {
                "series": {"points": points, "unit": "%", "as_of": END},
                "change": change,
                "events": events,
                "lanes": lanes.source_states(claimed),
            }
        ),
    )


def test_a_release_splits_the_topics_sessions_by_the_release_they_ran(
    release_story,
):
    found = topic_compare.compare_change(
        release_story["project"], release_story["metric"], DAY, END, _release()
    )
    assert found["days"] == 7
    assert found["with"]["value"] == pytest.approx(50.0, abs=0.5)
    assert found["without"]["value"] == pytest.approx(90.0, abs=0.5)
    assert found["share"] == pytest.approx(30 / 40)
    # What else the same two groups did on the same days.
    labels = {row["label"]: row for row in found["also_moved"]}
    cost = labels[topic_compare.COST_LABEL]
    assert cost["with"] == pytest.approx(0.02)
    assert cost["without"] == pytest.approx(0.01)
    # A release with no name has nothing its sessions kept.
    assert (
        topic_compare.compare_change(
            release_story["project"],
            release_story["metric"],
            DAY,
            END,
            _release(label=" "),
        )
        is None
    )
    assert topic_compare.release_values(_release()) == {"Agent 1.9"}
    assert topic_compare.other_lane("agent") == "model"
    assert topic_compare.other_lane("prompt") == "model"
    assert topic_compare.other_lane("model") == "prompt"


def test_only_a_named_release_is_a_topic_candidate():
    release = _release()
    spans = _release(origin=agent.FROM_SPANS, label="1.9.0", ref="1.9.0")
    marked = lanes.event(
        "agent", "marked-1", LANDED, "Hotfix", "from marked changes", ref=""
    )
    picked = explanations.topic_candidates([release, spans, marked], ONSET, "day")
    assert {event["id"] for event in picked} == {release["id"], spans["id"]}
    # The whole project's traces are not split by a release.
    assert explanations.candidates([release], ONSET, "day") == []


def test_a_topic_drop_that_follows_a_release_names_it_the_cause(release_story):
    release = _release()
    explanation = _stored(
        release_story["project"],
        release_story["metric"],
        [release],
        {"agent": agent.FROM_MARKERS},
    )
    explanations.compare_candidates(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result
    assert set(result["comparisons"]) == {release["id"]}
    assert result["cause_event_id"] == release["id"]
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["family"] == explain.AGENT
    step = next(row for row in result["waterfall"] if row["kind"] == "step")
    assert step["source"] == "agent"


def test_a_topic_release_cause_pairs_the_topics_own_sessions(
    release_story, monkeypatch
):
    """The spans keep no release to split runs by, so no rows or path are
    read; the topic's sessions keep the release they ran, so its matched
    pairs are read from them: each day and model pairs a session on 1.9
    with one on 1.8."""
    release = _release()
    explanation = _stored(
        release_story["project"],
        release_story["metric"],
        [release],
        {"agent": agent.FROM_MARKERS},
    )
    explanations.compare_candidates(str(explanation.id))
    explanations.decide(str(explanation.id))

    def no_spans_read():
        raise AssertionError("a release is not read from the spans")

    def store_down(*_):
        raise TrajectDbConnectionError("down")

    monkeypatch.setattr(explanations, "_behaviour", no_spans_read)
    monkeypatch.setattr(events, "connected_rows", store_down)
    explanations.summarise_behaviour(str(explanation.id))
    explanation.refresh_from_db()
    part = explanation.result["behaviour"]
    assert part["event_id"] == release["id"]
    assert part["reason"] is None
    # Nothing was read across every topic's runs.
    assert "across" not in part
    summary = part["summary"]
    assert summary["rows"] is None and summary["path"] is None
    assert summary["a"] == {"label": "Other releases"}
    assert summary["b"] == {"label": "Agent 1.9"}
    # On days 7 to 13, 4 sessions on 1.8 per day on one model and 6 on the
    # other each pair with one on 1.9: 70 pairs.
    flips = summary["flips"]
    assert flips["worse"] + flips["better"] + flips["same"] == 70
    assert flips["worse"] > flips["better"]
    assert summary["pairs_reason"] is None
    assert summary["example_pair"] is None


@pytest.fixture
def tone_story(observe_project, eval_template):
    """A topic whose Tone pass rate drops from about 92% to about 80% the
    day Tone's new version went live, with nothing else changed."""
    project = observe_project
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    topic = Topic.no_workspace_objects.create(
        project=project, lens="want", name="Track an order"
    )
    eval_template.config = {"output": "Pass/Fail"}
    eval_template.save(update_fields=["config"])
    config = CustomEvalConfig.objects.create(
        project=project, eval_template=eval_template, name="Tone"
    )
    key = str(config.id)
    for day in range(DAYS):
        for i in range(PER_DAY):
            at = DAY + timedelta(days=day, minutes=10 + i)
            passed = i % 25 != 0 and (day < 7 or i % 5 != 0)
            _fact(
                project,
                topic,
                at,
                "resolved",
                {"model": "gpt-5.1-mini"},
                evals={key: {"passed": passed}},
            )
    metric = topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": f"eval:{key}",
            "topic_id": str(topic.pk),
            "lens": "want",
        },
    )
    assert metric is not None
    return {"project": project, "metric": metric, "config": key}


def test_a_topics_eval_that_changed_is_the_verdict(tone_story):
    event = lanes.event(
        "eval",
        f"{tone_story['config']}:v4",
        LANDED,
        "Tone v4",
        "from Evals",
        ref=f"{tone_story['config']}:v4",
    )
    event["diff"] = {"config_id": tone_story["config"], "old_version": 3}
    explanation = _stored(
        tone_story["project"],
        tone_story["metric"],
        [event],
        {"eval": "from Evals"},
    )
    explanations.compare_candidates(str(explanation.id))
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result
    assert result["verdict"]["kind"] == explain.EVAL_CHANGED
    assert result["cause_event_id"] == event["id"]
    assert result["family"] == explain.MEASUREMENT
