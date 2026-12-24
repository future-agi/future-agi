"""Feedback score alerts: one label's scores, from the form to the message."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import pytest
from django.utils import timezone

from model_hub.models.develop_annotations import AnnotationsLabels
from model_hub.models.score import Score
from tracer.models.monitor import UserAlertMonitor, UserAlertMonitorLog
from tracer.models.project import Project
from tracer.utils import monitor as monitor_mod
from tracer.utils.monitor import (
    MonitorConfigError,
    _process_monitor,
    build_monitor_ch_builder,
)
from tracer.utils.monitor_graphs import get_graph_data

pytestmark = pytest.mark.django_db

URL = "/tracer/user-alerts/"
NOW = datetime(2026, 12, 20, 12, 20, tzinfo=UTC)
START, END = NOW - timedelta(hours=1), NOW
OPTIONS = {
    "options": [{"label": "Good"}, {"label": "Bad"}, {"label": "Off, topic"}],
    "multi_choice": True,
    "rule_prompt": "",
    "auto_annotate": False,
    "strategy": None,
}


@pytest.fixture(autouse=True)
def sent():
    messages: list[str] = []
    with mock.patch.object(
        monitor_mod,
        "_send_alert_email",
        side_effect=lambda _monitor, message, _type: messages.append(message),
    ):
        yield messages


@pytest.fixture
def make_label(organization, workspace, observe_project):
    def make(label_type="thumbs_up_down", name="Helpful", **fields):
        return AnnotationsLabels.no_workspace_objects.create(
            **{
                "name": name,
                "type": label_type,
                "organization": organization,
                "workspace": workspace,
                "project": observe_project,
                "settings": OPTIONS if label_type == "categorical" else {},
                **fields,
            }
        )

    return make


@pytest.fixture
def score(organization, workspace, observe_project):
    def add(label, value, at=NOW - timedelta(minutes=30), **fields):
        row = Score.no_workspace_objects.create(
            **{
                "source_type": "trace",
                "trace_id": uuid.uuid4(),
                "label": label,
                "value": value,
                "organization": organization,
                "workspace": workspace,
                "tracer_project_id": observe_project.id,
                **fields,
            }
        )
        Score.no_workspace_objects.filter(pk=row.pk).update(created_at=at)
        return row

    return add


@pytest.fixture
def make_monitor(organization, workspace, observe_project):
    def make(label, **fields):
        return UserAlertMonitor.objects.create(
            **{
                "organization": organization,
                "workspace": workspace,
                "project": observe_project,
                "name": f"Feedback {uuid.uuid4().hex[:6]}",
                "metric_type": "annotation_score",
                "metric": str(label.id) if label else None,
                "threshold_type": "static",
                "threshold_operator": "less_than",
                "critical_threshold_value": 70,
                "alert_frequency": 60,
                **fields,
            }
        )

    return make


def _value(monitor, start=START, end=END):
    return build_monitor_ch_builder(monitor).value(start, end)


@pytest.mark.parametrize(
    "label_type, option, values, expected",
    [
        # As the score forms and the API store them, then a bare value, as an
        # import leaves it. What is no answer of the label counts for nothing.
        (
            "thumbs_up_down",
            None,
            [{"value": "up"}, {"value": "down"}, {"value": "UP"}, "up", {"value": 7}],
            75.0,
        ),
        (
            "numeric",
            None,
            [{"value": 2}, {"value": 4.5}, {"value": "3.5"}, {"value": True}, "x"],
            pytest.approx(10 / 3),
        ),
        ("star", None, [{"rating": 5}, {"rating": 2}, {"text": "no"}], 3.5),
        (
            "categorical",
            "Good",
            [
                {"selected": ["Good"]},
                {"selected": ["Bad", "Good"]},
                {"selected": ["Bad"]},
                {"selected": "Good"},
                {"selected": []},
                {"selected": None},
            ],
            75.0,
        ),
        ("categorical", "Off, topic", [{"selected": ["Off, topic"]}], 100.0),
        ("thumbs_up_down", None, [], None),
        ("numeric", None, [{"value": "9" * 400}], None),
    ],
)
def test_each_label_type_measures_its_own_number(
    make_label, make_monitor, score, label_type, option, values, expected
):
    label = make_label(label_type)
    for value in values:
        score(label, value)
    monitor = make_monitor(label, threshold_metric_value=option)
    assert _value(monitor) == expected


def test_only_live_scores_of_this_label_project_and_window_count(
    make_label, make_monitor, score, organization, workspace
):
    label = make_label()
    score(label, {"value": "up"})
    down = {"value": "down"}
    score(make_label(name="Other"), down)
    score(label, down, tracer_project_id=uuid.uuid4())
    score(label, down, at=START - timedelta(seconds=1))
    score(label, down, at=END)
    score(label, down, deleted=True)
    score(label, down, source_type="dataset_row", trace_id=None)
    assert _value(make_monitor(label)) == 100.0


def test_the_source_filter_narrows_the_scores(make_label, make_monitor, score):
    label = make_label()
    score(label, {"value": "up"}, score_source="human")
    score(label, {"value": "down"}, score_source="api")
    assert _value(make_monitor(label)) == 50.0
    human = make_monitor(label, filters={"score_source": "human"})
    assert _value(human) == 100.0


def test_a_low_share_of_thumbs_up_sends_the_alert(
    make_label, make_monitor, score, sent
):
    label = make_label()
    monitor = make_monitor(label)
    _process_monitor(monitor, NOW)
    assert sent == []  # Nobody scored: no data, not a share of 0.

    score(label, {"value": "up"})
    score(label, {"value": "down"})
    _process_monitor(monitor, NOW)
    log = UserAlertMonitorLog.objects.get()
    assert log.type == "critical"
    assert "(50.00) breached" in log.message
    assert sent == [log.message]


def test_percentage_change_compares_with_the_scores_before(
    make_label, make_monitor, score, sent
):
    label = make_label("numeric")
    monitor = make_monitor(
        label,
        threshold_type="percentage_change",
        critical_threshold_value=30,
        auto_threshold_time_window=1440,
    )
    for hours in (3, 5, 7):
        score(label, {"value": 4}, at=NOW - timedelta(hours=hours))
    score(label, {"value": 3})
    _process_monitor(monitor, NOW)
    assert sent == []
    score(label, {"value": 1})
    _process_monitor(monitor, NOW)
    assert len(sent) == 1


def test_an_anomaly_alert_works_on_a_feedback_score(
    make_label, make_monitor, score, sent
):
    label = make_label("numeric")
    monitor = make_monitor(
        label,
        threshold_type="anomaly_detection",
        critical_threshold_value=None,
        last_evaluation_state="normal",
        last_evaluation_at=NOW - timedelta(hours=1),
    )
    for hours in range(2, 9):
        score(label, {"value": 4}, at=NOW - timedelta(hours=hours))
    score(label, {"value": 1})
    _process_monitor(monitor, NOW)
    assert len(sent) == 1
    assert "is below the range it usually keeps" in sent[0]


def test_the_graph_draws_one_point_per_bucket_with_scores(
    make_label, make_monitor, score
):
    label = make_label()
    hour = datetime(2026, 12, 20, 10, tzinfo=UTC)
    score(label, {"value": "up"}, at=hour + timedelta(minutes=1))
    score(label, {"value": "down"}, at=hour + timedelta(minutes=59))
    score(label, {"value": "up"}, at=hour + timedelta(hours=3))
    points = get_graph_data(
        make_monitor(label), hour - timedelta(hours=6), hour + timedelta(hours=6)
    )
    assert points == [
        {"timestamp": hour.isoformat(), "value": 50.0},
        {"timestamp": (hour + timedelta(hours=3)).isoformat(), "value": 100.0},
    ]


def test_an_alert_saved_without_a_label_is_a_quiet_misconfiguration(
    make_label, make_monitor, sent, auth_client
):
    # v1.68.0 had no label field, so every such alert it saved looks like this.
    monitor = make_monitor(None)
    # The task logs this one and does not retry it.
    with pytest.raises(MonitorConfigError):
        _process_monitor(monitor, NOW)
    assert sent == []

    detail = auth_client.get(f"{URL}{monitor.id}/details/").json()["result"]
    assert detail["metric_name"] == "Feedback score (no label chosen)"
    # It can still be renamed and muted; a change of its rule needs a label.
    for change, code in (
        ({"is_mute": True}, 200),
        ({"name": "Renamed"}, 200),
        ({"metric_type": "annotation_score"}, 400),
        ({"metric": str(make_label().id)}, 200),
    ):
        response = auth_client.patch(f"{URL}{monitor.id}/", change, format="json")
        assert response.status_code == code, (change, response.json())


def _payload(project, **fields):
    return {
        "name": f"Feedback {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": "annotation_score",
        "threshold_type": "static",
        "threshold_operator": "less_than",
        "critical_threshold_value": 70,
        "warning_threshold_value": 80,
        "alert_frequency": 60,
        "notification_emails": ["oncall@example.com"],
        "filters": {},
        **fields,
    }


def test_the_form_saves_an_alert_on_a_label_it_was_offered(
    auth_client, observe_project, make_label, score, sent
):
    thumbs = make_label(name="Helpful")
    topic = make_label("categorical", name="Topic")
    make_label("text", name="Comment")
    elsewhere = make_label(name="Scored here", project=None)
    make_label(name="Never scored here", project=None)
    score(elsewhere, {"value": "up"})

    response = auth_client.get(
        f"{URL}metric-options/", {"project_id": str(observe_project.id)}
    )
    offered = [
        (option["id"], option["name"], option["output_type"], option["choices"])
        for option in response.json()["result"]
        if option["metric_type"] == "annotation_score"
    ]
    assert offered == [
        (str(thumbs.id), "Helpful", "thumbs_up_down", []),
        (str(elsewhere.id), "Scored here", "thumbs_up_down", []),
        (str(topic.id), "Topic", "categorical", ["Good", "Bad", "Off, topic"]),
    ]

    payload = _payload(
        observe_project,
        metric=str(topic.id),
        threshold_metric_value="Good",
        filters={"score_source": "human"},
    )
    response = auth_client.post(URL, payload, format="json")
    assert response.status_code == 200, response.json()
    monitor = UserAlertMonitor.objects.get(name=payload["name"])
    now = timezone.now()
    score(topic, {"selected": ["Bad"]}, at=now - timedelta(minutes=5))
    _process_monitor(monitor, now)
    assert len(sent) == 1
    listed = auth_client.get(f"{URL}list_monitors/").json()["result"]["table"]
    assert listed[0]["metric_type"] == "Topic (Good)"


def test_a_feedback_alert_can_be_moved_to_an_ordinary_metric(
    auth_client, observe_project, make_label, make_monitor
):
    monitor = make_monitor(
        make_label("categorical", name="Topic"),
        threshold_metric_value="Good",
        filters={"score_source": "human"},
    )
    # What the form sends: no label and no choice for a type that takes none.
    body = _payload(observe_project, metric_type="token_usage")
    response = auth_client.patch(f"{URL}{monitor.id}/", body, format="json")
    assert response.status_code == 200, response.json()
    monitor.refresh_from_db()
    assert (
        monitor.metric_type,
        monitor.metric,
        monitor.threshold_metric_value,
        monitor.filters,
    ) == ("token_usage", None, None, {})


def test_a_new_type_does_not_take_over_what_the_old_one_picked(
    auth_client, observe_project, make_label, make_monitor
):
    topic = make_label("categorical", name="Topic")
    monitor = make_monitor(topic, threshold_metric_value="Good")
    url = f"{URL}{monitor.id}/"

    # Of the same type, a choice that is left out is the saved one.
    body = _payload(observe_project, metric=str(topic.id))
    response = auth_client.patch(url, body, format="json")
    assert response.status_code == 200, response.json()
    monitor.refresh_from_db()
    assert (monitor.metric, monitor.threshold_metric_value) == (str(topic.id), "Good")

    # A label is no evaluation: the new type needs its own.
    body = _payload(observe_project, metric_type="evaluation_metrics")
    response = auth_client.patch(url, body, format="json")
    assert response.status_code == 400
    assert "Metric is required" in str(response.json())

    # Nor is an evaluation's choice an option of the label.
    UserAlertMonitor.objects.filter(pk=monitor.pk).update(
        metric_type="evaluation_metrics", metric=str(uuid.uuid4())
    )
    body = _payload(observe_project, metric=str(topic.id))
    response = auth_client.patch(url, body, format="json")
    assert response.status_code == 400
    assert "threshold_metric_value" in str(response.json())
    monitor.refresh_from_db()
    assert monitor.metric_type == "evaluation_metrics"


@pytest.mark.parametrize(
    "fields, refused",
    [
        ({}, "metric"),
        ({"metric": "not-a-uuid"}, "metric"),
        ({"metric": str(uuid.uuid4())}, "metric"),
        ({"metric": "text"}, "metric"),
        ({"metric": "foreign"}, "metric"),
        ({"metric": "categorical"}, "threshold_metric_value"),
        (
            {"metric": "categorical", "threshold_metric_value": "Great"},
            "threshold_metric_value",
        ),
        (
            {"metric": "thumbs_up_down", "threshold_metric_value": "Good"},
            "threshold_metric_value",
        ),
        (
            {"metric": "thumbs_up_down", "filters": {"observation_type": ["llm"]}},
            "filters",
        ),
        (
            {"metric": "thumbs_up_down", "filters": {"score_source": "nobody"}},
            "score_source",
        ),
    ],
)
def test_an_alert_that_could_never_fire_is_refused(
    auth_client, organization, workspace, observe_project, make_label, fields, refused
):
    if fields.get("metric") in ("text", "categorical", "thumbs_up_down"):
        fields = {**fields, "metric": str(make_label(fields["metric"]).id)}
    elif fields.get("metric") == "foreign":
        other = Project.objects.create(
            name="Another project",
            organization=organization,
            workspace=workspace,
            model_type="GenerativeLLM",
            trace_type="observe",
        )
        fields = {**fields, "metric": str(make_label(project=other).id)}
    response = auth_client.post(URL, _payload(observe_project, **fields), format="json")
    assert response.status_code == 400
    assert refused in str(response.json())
    assert not UserAlertMonitor.objects.filter(metric_type="annotation_score").exists()


def test_the_preview_draws_an_unsaved_feedback_alert(
    auth_client, observe_project, make_label, score
):
    label = make_label()
    score(label, {"value": "up"}, at=timezone.now() - timedelta(hours=2))
    response = auth_client.post(
        f"{URL}preview-graph/",
        _payload(observe_project, metric=str(label.id)),
        format="json",
    )
    assert response.status_code == 200, response.json()
    assert [point["value"] for point in response.json()["result"]] == [100.0]
