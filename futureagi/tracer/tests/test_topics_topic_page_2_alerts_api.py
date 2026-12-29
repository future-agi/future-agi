"""Topic alerts: GET/POST /tracer/topics/alerts/ (E39, E40) and PATCH/DELETE
/tracer/topics/alerts/<alert_id>/ (E41, E42).

An alert is an Observe alert monitor with a topic metric type, so it is also
listed in Observe › Alerts with its type's label. A second alert for the same
topic, grouping, condition and measure updates the first. An alert on a hidden or
merged topic can't be added or turned back on, and reads as disabled as soon
as the topic is hidden, without waiting for the hourly check. Project-wide
drop, growth and new-topic alerts carry no topic. Viewers may read but not
write; everything answers 409 until Topics is live.

The live value the rows show is stubbed.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from django.db import connection
from django.utils import timezone
from rest_framework import status

from tfc.ee_gating import FeatureUnavailable
from tracer.models.monitor import UserAlertMonitor
from tracer.models.topics import TopicConfig, TopicStatus
from tracer.services.topics import alerts
from tracer.tests._topics import live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

pytestmark = pytest.mark.django_db

ALERTS = "/tracer/topics/alerts/"
SLACK = "https://hooks.slack.com/services/T000/B000/topics-fixture"
SAME_CONDITION = json.loads(
    (
        Path(__file__).resolve().parents[3]
        / "api_contracts"
        / "topics"
        / "alert-same-condition-cases.json"
    ).read_text()
)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


@pytest.fixture(autouse=True)
def values(monkeypatch):
    """Resolution 61% over the last day, from 100 units a day."""
    monkeypatch.setattr(alerts, "current_reading", lambda *args, **kwargs: (0.61, 100))
    monkeypatch.setattr(alerts, "unit_count", lambda *args, **kwargs: 100)


def create(client, project, **body):
    payload = {
        "project_id": str(project.id),
        "lens": "want",
        "kind": "measure_below",
        "measure": "resolution_rate",
        "threshold": 0.85,
        "slack_webhook_url": SLACK,
        "emails": [],
        **body,
    }
    return client.post(ALERTS, payload, format="json")


def listed(client, project, **query):
    return client.get(ALERTS, {"project_id": str(project.id), **query})


def change(client, alert_id, **body):
    return client.patch(f"{ALERTS}{alert_id}/", body, format="json")


def remove(client, alert_id):
    return client.delete(f"{ALERTS}{alert_id}/")


def test_an_alert_is_an_observe_monitor(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = create(auth_client, observe_project, topic_id=str(refunds.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    row = response.json()["result"]["alert"]
    monitor = UserAlertMonitor.objects.get(id=row["id"])
    assert monitor.metric_type == "topic_measure"
    assert monitor.metric == str(refunds.id)
    assert {k: monitor.filters[k] for k in ("lens", "measure", "kind")} == {
        "lens": "want",
        "measure": "resolution_rate",
        "kind": "measure_below",
    }
    assert monitor.threshold_type == "static"
    assert monitor.threshold_operator == "less_than"
    assert monitor.critical_threshold_value == 0.85
    assert monitor.alert_frequency == 60
    assert monitor.workspace_id == observe_project.workspace_id
    assert monitor.project_id == observe_project.id
    assert monitor.slack_webhook_url == SLACK
    assert monitor.name == "Topic · Refund status · resolution rate below 85%"
    assert row["topic_id"] == str(refunds.id)
    assert row["status"] == "on"
    assert row["disabled_reason"] is None
    assert row["frequency_min"] == 60
    assert row["send_to"] == {"slack": True, "emails": [], "other": False}
    assert row["last_value"] == 0.61
    assert row["fires_now"] is True


def test_a_row_says_when_nobody_is_told_any_more(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    made = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        slack_webhook_url=None,
        emails=["ops@example.com"],
    ).json()["result"]["alert"]
    monitor = UserAlertMonitor.objects.get(id=made["id"])

    def send_to():
        [row] = listed(auth_client, observe_project).json()["result"]["alerts"]
        assert row["status"] == "on"
        return row["send_to"]

    # The link in its mails takes an address off (email_unsubscribe).
    monitor.notification_emails = []
    monitor.save()
    assert send_to() == {"slack": False, "emails": [], "other": False}
    # Set by the API, not by a form of Topics.
    monitor.pagerduty_routing_key = "routing-key"
    monitor.save()
    assert send_to() == {"slack": False, "emails": [], "other": True}


def test_a_second_alert_for_the_same_condition_updates_the_first(
    auth_client, observe_project
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    first = create(auth_client, observe_project, topic_id=str(refunds.id))
    second = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        threshold=0.8,
        slack_webhook_url=None,
    )

    assert second.status_code == status.HTTP_200_OK, second.content
    assert (
        second.json()["result"]["alert"]["id"] == first.json()["result"]["alert"]["id"]
    )
    monitors = UserAlertMonitor.objects.filter(project=observe_project)
    assert monitors.count() == 1
    monitor = monitors.get()
    assert monitor.critical_threshold_value == 0.8
    # No webhook on the second call keeps the saved one.
    assert monitor.slack_webhook_url == SLACK
    assert monitor.name.endswith("below 80%")


def _at_plan_limit(monkeypatch) -> list[int]:
    """Refuse every monitor create; returns the counts the check was asked with."""
    asked: list[int] = []

    def refuse(resource, *, org_id, current_count):
        asked.append(current_count)
        raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", refuse)
    return asked


def test_new_topic_alert_refused_at_plan_limit(
    auth_client, organization, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    before = UserAlertMonitor.no_workspace_objects.filter(
        organization=organization
    ).count()
    asked = _at_plan_limit(monkeypatch)

    response = create(auth_client, observe_project, topic_id=str(refunds.id))

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.content
    assert asked == [before]
    assert (
        UserAlertMonitor.no_workspace_objects.filter(organization=organization).count()
        == before
    )


def test_existing_topic_alert_updates_at_plan_limit(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    first = create(auth_client, observe_project, topic_id=str(refunds.id))
    asked = _at_plan_limit(monkeypatch)

    second = create(
        auth_client, observe_project, topic_id=str(refunds.id), threshold=0.8
    )

    assert second.status_code == status.HTTP_200_OK, second.content
    assert (
        second.json()["result"]["alert"]["id"] == first.json()["result"]["alert"]["id"]
    )
    assert asked == []
    monitor = UserAlertMonitor.objects.get(project=observe_project)
    assert monitor.critical_threshold_value == 0.8


def test_an_alert_on_another_measure_is_a_second_alert(auth_client, observe_project):
    """Regression guard: the lookup already keyed on the stored measure, so
    this passes without the legacy-row change; it pins the measure_below case
    beside the measure_above one below."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    first = create(auth_client, observe_project, topic_id=str(refunds.id))
    second = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        measure="satisfied_share",
        threshold=0.6,
    )

    assert second.status_code == status.HTTP_200_OK, second.content
    first_id = first.json()["result"]["alert"]["id"]
    assert second.json()["result"]["alert"]["id"] != first_id
    assert UserAlertMonitor.objects.filter(project=observe_project).count() == 2
    kept = UserAlertMonitor.objects.get(id=first_id)
    assert kept.filters["measure"] == "resolution_rate"
    assert kept.critical_threshold_value == 0.85
    rows = listed(auth_client, observe_project, topic_id=str(refunds.id)).json()
    assert sorted(row["measure"] for row in rows["result"]["alerts"]) == [
        "resolution_rate",
        "satisfied_share",
    ]


@pytest.mark.parametrize(
    "stored", ["missing", None, ""], ids=["no key", "null", "empty"]
)
def test_an_alert_saved_without_a_measure_is_updated_on_the_default_one(
    auth_client, observe_project, stored
):
    """A row saved before the measure was stored: matching on the stored
    measure alone missed it and added a second alert on the default one."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    first = create(auth_client, observe_project, topic_id=str(refunds.id))
    old = UserAlertMonitor.objects.get(id=first.json()["result"]["alert"]["id"])
    old.filters = {k: v for k, v in old.filters.items() if k != "measure"}
    if stored != "missing":
        old.filters["measure"] = stored
    old.save()

    again = create(
        auth_client, observe_project, topic_id=str(refunds.id), threshold=0.8
    )

    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"]["alert"]["id"] == str(old.id)
    monitors = UserAlertMonitor.objects.filter(project=observe_project)
    assert monitors.count() == 1
    assert monitors.get().filters["measure"] == "resolution_rate"


@pytest.mark.parametrize(
    "case", SAME_CONDITION["cases"], ids=[c["name"] for c in SAME_CONDITION["cases"]]
)
def test_when_a_save_updates_the_saved_alert(observe_project, case):
    """The frontend's sameTopicAlert and trackedAlerts read the same cases."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    def save(spec, on_topic):
        return alerts.save_alert(
            observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            user=None,
            topic=refunds if on_topic else None,
            lens=spec["lens"],
            kind=spec["kind"],
            measure=spec["measure"],
            threshold=0.5,
            slack_webhook_url=SLACK,
        )

    saved = save(case["saved"], case["saved"]["topic"])
    if case.get("stored_without_measure"):
        saved.filters = {k: v for k, v in saved.filters.items() if k != "measure"}
        saved.save()

    again = save(case["save"], True)

    assert (again.id == saved.id) is case["updates"]


def test_an_alert_on_another_measure_leaves_the_first(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    first, second = (
        create(
            auth_client,
            observe_project,
            topic_id=str(refunds.id),
            kind="measure_above",
            measure=measure,
            threshold=threshold,
        ).json()["result"]["alert"]
        for measure, threshold in (("resolution_rate", 0.9), ("ended_badly", 0.2))
    )

    assert first["id"] != second["id"]
    kept = UserAlertMonitor.objects.get(id=first["id"])
    assert kept.filters["measure"] == "resolution_rate"
    assert kept.critical_threshold_value == 0.9


@pytest.mark.django_db(transaction=True)
def test_two_saves_at_once_make_one_alert(auth_client, observe_project, monkeypatch):
    """Both look for the topic's alert before either has saved it, unless the
    second waits for the first."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    both = threading.Barrier(2)
    named = alerts._unique_name

    def name_together(*args, **kwargs):
        try:
            both.wait(timeout=1)
        except threading.BrokenBarrierError:
            pass
        return named(*args, **kwargs)

    monkeypatch.setattr(alerts, "_unique_name", name_together)

    def save():
        try:
            alerts.save_alert(
                observe_project,
                organization=observe_project.organization,
                workspace=observe_project.workspace,
                user=None,
                topic=refunds,
                lens="want",
                kind="measure_above",
                measure="resolution_rate",
                threshold=0.9,
                emails=["owner@example.com"],
            )
        finally:
            connection.close()

    threads = [threading.Thread(target=save) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)

    assert UserAlertMonitor.objects.filter(project=observe_project).count() == 1


def test_one_monitor_per_condition(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    create(auth_client, observe_project, topic_id=str(refunds.id))
    create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        kind="measure_above",
        threshold=0.87,
    )
    jump = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        kind="volume_jump",
        threshold=50,
    )

    assert jump.status_code == status.HTTP_200_OK, jump.content
    names = sorted(
        UserAlertMonitor.objects.filter(project=observe_project).values_list(
            "name", flat=True
        )
    )
    assert names == [
        "Topic · Refund status · resolution rate back above 87%",
        "Topic · Refund status · resolution rate below 85%",
        "Topic · Refund status · sessions up 50% in a day",
    ]
    monitor = UserAlertMonitor.objects.get(id=jump.json()["result"]["alert"]["id"])
    assert monitor.metric_type == "topic_volume"
    assert monitor.critical_threshold_value == 50


@pytest.mark.parametrize("closed", [TopicStatus.HIDDEN, TopicStatus.MERGED])
def test_a_hidden_or_merged_topic_takes_no_alert(auth_client, observe_project, closed):
    live(observe_project)
    target = topic(observe_project, "Refunds")
    fields = {"status": closed}
    if closed == TopicStatus.MERGED:
        fields["merged_into"] = target
    gone = topic(observe_project, "Where is my refund", **fields)

    response = create(auth_client, observe_project, topic_id=str(gone.id))

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "topic_unavailable"
    assert not UserAlertMonitor.objects.filter(project=observe_project).exists()


def test_a_topic_of_another_grouping_takes_no_alert(auth_client, observe_project):
    live(observe_project)
    short = topic(observe_project, "Said done", lens="short")
    response = create(auth_client, observe_project, topic_id=str(short.id), lens="want")
    assert response.status_code == status.HTTP_409_CONFLICT


def test_rows_read_disabled_once_the_topic_is_hidden(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]
    refunds.status = TopicStatus.HIDDEN
    refunds.save()

    response = listed(auth_client, observe_project, topic_id=str(refunds.id))

    assert response.status_code == status.HTTP_200_OK, response.content
    [row] = response.json()["result"]["alerts"]
    assert row["id"] == alert_id
    assert row["status"] == "disabled"
    assert row["disabled_reason"] == "topic_hidden"
    assert row["fires_now"] is False
    # Read at request time: nothing was evaluated or muted.
    assert UserAlertMonitor.objects.get(id=alert_id).is_mute is False


def test_rows_list_project_wide_alerts_too(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    create(auth_client, observe_project, topic_id=str(refunds.id))
    drop = create(
        auth_client,
        observe_project,
        topic_id=None,
        kind="measure_drop_points",
        threshold=0.1,
        name="Topics · Resolution drop",
    )
    new = create(
        auth_client,
        observe_project,
        topic_id=None,
        kind="new_topic",
        threshold=0,
    )

    assert drop.status_code == status.HTTP_200_OK, drop.content
    assert new.status_code == status.HTTP_200_OK, new.content
    rows = listed(auth_client, observe_project).json()["result"]["alerts"]
    assert len(rows) == 3
    project_wide = {r["kind"]: r for r in rows if r["topic_id"] is None}
    assert set(project_wide) == {"measure_drop_points", "new_topic"}
    assert project_wide["measure_drop_points"]["name"] == "Topics · Resolution drop"
    assert project_wide["new_topic"]["name"] == "Topics · new topic in What users want"
    only_topic = listed(auth_client, observe_project, topic_id=str(refunds.id))
    assert len(only_topic.json()["result"]["alerts"]) == 1


def test_a_kind_change_re_derives_the_operator_and_name(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]

    response = change(auth_client, alert_id, kind="measure_above")

    assert response.status_code == status.HTTP_200_OK, response.content
    monitor = UserAlertMonitor.objects.get(id=alert_id)
    assert monitor.threshold_operator == "greater_than"
    assert monitor.metric_type == "topic_measure"
    assert monitor.filters["kind"] == "measure_above"
    assert monitor.name == "Topic · Refund status · resolution rate back above 85%"
    assert response.json()["result"]["alert"]["kind"] == "measure_above"


def test_a_blank_webhook_keeps_it_and_null_clears_it(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]

    change(auth_client, alert_id, slack_webhook_url="", threshold=0.7)
    monitor = UserAlertMonitor.objects.get(id=alert_id)
    assert monitor.slack_webhook_url == SLACK
    assert monitor.critical_threshold_value == 0.7

    change(auth_client, alert_id, slack_webhook_url=None)
    assert UserAlertMonitor.objects.get(id=alert_id).slack_webhook_url is None


def test_an_alert_on_a_hidden_topic_stays_off(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]
    refunds.status = TopicStatus.HIDDEN
    refunds.save()

    response = change(auth_client, alert_id, is_mute=False)

    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topic_unavailable"


def test_delete_soft_deletes(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]

    response = remove(auth_client, alert_id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {"deleted": True}
    assert not UserAlertMonitor.objects.filter(id=alert_id).exists()
    assert UserAlertMonitor.all_objects.get(id=alert_id).deleted is True
    assert remove(auth_client, alert_id).status_code == 404


def test_an_unknown_alert_is_not_found(auth_client, observe_project):
    live(observe_project)
    assert change(auth_client, uuid.uuid4(), threshold=0.5).status_code == 404


@pytest.mark.parametrize(
    "body",
    [
        {"threshold": 1.5},
        {"kind": "volume_jump", "threshold": 0.5},
        {"kind": "new_topic"},
        {"slack_webhook_url": "http://example.com/hook"},
        # https, but not a Slack incoming webhook: refused, not a failed save.
        {"slack_webhook_url": "https://example.com/hook"},
        {"emails": [f"p{n}@example.com" for n in range(6)]},
        # Skill file-read evidence and its containers are never a measure.
        {"measure": "attr:fi.skill.files_read.dropped_count"},
        {"measure": "attr:fi.skill"},
    ],
)
def test_bad_alerts_are_refused(auth_client, observe_project, body):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    response = create(auth_client, observe_project, topic_id=str(refunds.id), **body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


@pytest.mark.parametrize(
    ("body", "details"),
    [
        (
            {"slack_webhook_url": "https://example.com/hook"},
            {"slack_webhook_url": ["Enter a valid Slack incoming-webhook URL."]},
        ),
        (
            {"slack_webhook_url": None, "emails": ["someone"]},
            {"emails": ["0: Enter a valid email address."]},
        ),
    ],
)
def test_an_alert_names_the_refused_destination(
    auth_client, observe_project, body, details
):
    """The Watch after release dialog reads the refused field from here."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = create(auth_client, observe_project, topic_id=str(refunds.id), **body)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["details"] == details


def test_a_new_alert_needs_somewhere_to_send(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    refused = create(
        auth_client, observe_project, topic_id=str(refunds.id), slack_webhook_url=None
    )
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert "Slack webhook or an email" in refused.content.decode()
    assert not UserAlertMonitor.objects.filter(project=observe_project).exists()

    # Once Topics sends to a webhook, a new alert without one keeps sending there.
    create(auth_client, observe_project, topic_id=str(refunds.id))
    second = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        kind="volume_jump",
        threshold=50,
        slack_webhook_url=None,
    )
    assert second.status_code == status.HTTP_200_OK, second.content
    monitor = UserAlertMonitor.objects.get(id=second.json()["result"]["alert"]["id"])
    assert monitor.slack_webhook_url == SLACK

    # An email alone is a destination.
    by_email = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        kind="measure_above",
        threshold=0.9,
        slack_webhook_url=None,
        emails=["owner@example.com"],
    )
    assert by_email.status_code == status.HTTP_200_OK, by_email.content


def test_a_below_alert_needs_a_topic(auth_client, observe_project):
    live(observe_project)
    response = create(auth_client, observe_project, topic_id=None)
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_a_viewer_may_read_but_not_write(
    auth_client, organization, workspace, observe_project
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]
    client = viewer(organization, workspace)

    assert listed(client, observe_project).status_code == status.HTTP_200_OK
    assert create(client, observe_project, topic_id=str(refunds.id)).status_code == 403
    assert change(client, alert_id, threshold=0.5).status_code == 403
    assert remove(client, alert_id).status_code == 403


def test_conflicts_until_topics_is_live(auth_client, observe_project):
    refunds = topic(observe_project, "Refund status")
    assert listed(auth_client, observe_project).status_code == 409
    TopicConfig.objects.create(project=observe_project, enabled=False, status="off")
    response = create(auth_client, observe_project, topic_id=str(refunds.id))
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"


def test_the_alert_is_listed_in_observe_alerts(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    alert_id = create(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alert"]["id"]

    response = auth_client.get(
        "/tracer/user-alerts/list_monitors/", {"project_id": str(observe_project.id)}
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row for row in response.json()["result"]["table"]}
    assert rows[alert_id]["metric_type"] == "Topic measure"


OBSERVE = "/tracer/user-alerts/"


@pytest.fixture
def watched(auth_client, observe_project):
    """A topic and the id of the alert its page saved."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    response = create(
        auth_client,
        observe_project,
        topic_id=str(refunds.id),
        emails=["owner@example.com"],
    )
    return refunds, response.json()["result"]["alert"]["id"]


def test_observe_reads_what_the_alert_watches(auth_client, observe_project, watched):
    """The fields the web page's topic link and condition are made from."""
    refunds, alert_id = watched

    details = auth_client.get(f"{OBSERVE}{alert_id}/details/").json()["result"]

    assert details["metric_type"] == "topic_measure"
    assert details["metric"] == str(refunds.id)
    assert details["project"] == str(observe_project.id)
    assert details["critical_threshold_value"] == 0.85
    assert details["warning_threshold_value"] is None
    assert details["filters"] == {
        "lens": "want",
        "measure": "resolution_rate",
        "kind": "measure_below",
        "auto_name": True,
    }
    # Its chart is drawn on the topic page only.
    assert auth_client.get(f"{OBSERVE}{alert_id}/graph/").status_code == 400


@pytest.mark.parametrize(
    "body",
    [
        {"is_mute": True},
        {"name": "Refunds went wrong"},
        {"notification_emails": ["other@example.com"]},
    ],
)
def test_observe_can_mute_rename_and_resend(auth_client, watched, body):
    refunds, alert_id = watched

    response = auth_client.patch(f"{OBSERVE}{alert_id}/", body, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    monitor = UserAlertMonitor.objects.get(id=alert_id)
    [(field, value)] = body.items()
    assert getattr(monitor, field) == value
    # Still the same condition on the same topic.
    assert (monitor.metric, monitor.metric_type) == (str(refunds.id), "topic_measure")
    assert monitor.filters["kind"] == "measure_below"


@pytest.mark.parametrize(
    "body",
    [
        {"metric_type": "topic_measure", "filters": {}},
        {"filters": {}},
        {"critical_threshold_value": 85},
        {"threshold_operator": "greater_than"},
        {"metric": str(uuid.uuid4())},
    ],
)
def test_observe_cannot_break_the_condition(auth_client, watched, body):
    refunds, alert_id = watched

    response = auth_client.patch(f"{OBSERVE}{alert_id}/", body, format="json")

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    monitor = UserAlertMonitor.objects.get(id=alert_id)
    assert monitor.metric == str(refunds.id)
    assert monitor.filters["kind"] == "measure_below"
    assert monitor.critical_threshold_value == 0.85


@pytest.mark.parametrize("metric_type", alerts.TOPIC_METRIC_TYPES)
def test_observe_adds_no_topic_alert_without_a_topic(
    auth_client, observe_project, watched, metric_type
):
    """One with no topic and no condition would look on and never send."""
    _, alert_id = watched
    form = {
        "metric_type": metric_type,
        "threshold_type": "static",
        "threshold_operator": "less_than",
        "critical_threshold_value": 0.85,
        "alert_frequency": 60,
        "filters": {},
        "notification_emails": ["owner@example.com"],
    }

    new = auth_client.post(
        OBSERVE,
        {**form, "name": "New", "project": str(observe_project.id)},
        format="json",
    )
    copy = auth_client.post(
        f"{OBSERVE}duplicate/",
        {"id": alert_id, "name": "Copy", "definition": form},
        format="json",
    )

    assert (new.status_code, copy.status_code) == (400, 400), copy.content
    assert UserAlertMonitor.objects.filter(project=observe_project).count() == 1
    options = auth_client.get(
        f"{OBSERVE}metric-options/", {"project_id": str(observe_project.id)}
    ).json()["result"]
    offered = {option["metric_type"] for option in options}
    assert metric_type not in offered
    assert "count_of_errors" in offered


def test_a_mute_and_a_delete_in_observe_reach_the_topic(
    auth_client, observe_project, watched
):
    refunds, alert_id = watched
    muted = auth_client.post(
        f"{OBSERVE}bulk-mute/", {"ids": [alert_id], "is_mute": True}, format="json"
    )
    assert muted.status_code == status.HTTP_200_OK, muted.content
    [row] = listed(auth_client, observe_project, topic_id=str(refunds.id)).json()[
        "result"
    ]["alerts"]
    assert row["status"] == "muted"

    gone = auth_client.delete(OBSERVE, {"ids": [alert_id]}, format="json")
    assert gone.status_code == status.HTTP_200_OK, gone.content
    rows = listed(auth_client, observe_project, topic_id=str(refunds.id))
    assert rows.json()["result"]["alerts"] == []


def test_alert_for_topic_prefers_below_then_above_then_growth(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    for kind, threshold in (
        ("volume_jump", 50),
        ("measure_above", 0.87),
        ("measure_below", 0.85),
    ):
        alerts.save_alert(
            observe_project,
            organization=observe_project.organization,
            workspace=observe_project.workspace,
            user=None,
            topic=refunds,
            lens="want",
            kind=kind,
            measure="resolution_rate",
            threshold=threshold,
            slack_webhook_url=SLACK,
        )

    picked = alerts.alert_for_topic(observe_project, refunds.id)

    assert picked["kind"] == "measure_below"
    assert picked["threshold"] == 0.85
    assert picked["measure"] == "resolution_rate"
    assert alerts.alert_for_topic(observe_project, uuid.uuid4()) is None


def test_what_an_alert_would_judge_is_told_before_it_is_saved(
    auth_client, organization, workspace, observe_project, monkeypatch
):
    """The same answer the saved alert's row gives: value, days, or too few."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    where = {"project_id": str(observe_project.id), "topic_id": str(refunds.id)}

    def asked(client=auth_client, **query):
        return client.get(f"{ALERTS}level/", {**where, **query})

    response = asked(viewer(organization, workspace), kind="measure_above")
    assert response.status_code == status.HTTP_200_OK, response.content
    judged = {
        "judged": True,
        "units": 100,
        "needed": 30,
        "days": 1,
        "judged_from": None,
        "line": None,
        "margin_over": None,
        "margin_under": None,
    }
    # With no line yet: a goal to start one from, a step on from today.
    assert response.json()["result"] == {
        "value": 0.61,
        "level": judged,
        "goal": 0.65,
        "behind": False,
    }
    # With one: how far from it 100 sessions must be to be past it. Coming from
    # 61% they are over it sooner, for that is a change.
    lined = asked(kind="measure_above", threshold=0.85).json()["result"]
    margins = {"margin_over": 0.0152, "margin_under": 0.1071}
    assert lined["level"] == {**judged, **margins}
    assert (lined["goal"], lined["behind"]) == (None, None)
    assert asked(kind="measure_above", threshold=1.4).status_code == 400
    saved = create(auth_client, observe_project, topic_id=str(refunds.id)).json()
    assert saved["result"]["alert"]["level"] == lined["level"]

    monkeypatch.setattr(alerts, "all_units", lambda *args: 100)
    monkeypatch.setattr(alerts, "unit_count", lambda *args: 9)
    counted = asked(kind="volume_below", threshold=2).json()["result"]
    assert counted["value"] is None
    assert counted["level"] == {**judged, "judged": False, "units": 9, "days": 14}
    # A project whose traffic only began says from when a count is judged.
    began = timezone.now() - timedelta(days=2)
    monkeypatch.setattr(alerts, "traffic_began", lambda *args: began)
    early = asked(kind="volume_below", threshold=60).json()["result"]["level"]
    assert early["judged"] is False
    assert early["judged_from"] == (began + timedelta(days=8)).isoformat()

    # A count that is judged has a goal of the days it was judged on: here one
    # day of 60, and 40 the day before.
    long_ago = timezone.now() - timedelta(days=60)
    monkeypatch.setattr(alerts, "traffic_began", lambda *args: long_ago)

    def units_in(_project, _topic, _lens, window):
        return 60 if window[1] > timezone.now() - timedelta(hours=1) else 40

    monkeypatch.setattr(alerts, "unit_count", units_in)
    judged_count = asked(kind="volume_below", threshold=50).json()["result"]
    assert (judged_count["value"], judged_count["level"]["days"]) == (60, 1)
    assert (judged_count["goal"], judged_count["behind"]) == (40, None)

    assert asked(kind="volume_below", threshold=0).status_code == 400
    assert asked(kind="new_topic").status_code == 400
    other = topic(observe_project, "Gone")
    other.delete()
    assert asked(kind="measure_above", topic_id=str(other.id)).status_code == 404


def test_a_row_names_who_made_the_alert(auth_client, observe_project, user):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    row = create(auth_client, observe_project, topic_id=str(refunds.id)).json()

    assert row["result"]["alert"]["made_by"] == {"id": str(user.id), "name": user.name}


def test_hiding_and_unhiding_mutes_and_restores(observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    monitor = alerts.save_alert(
        observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        user=None,
        topic=refunds,
        lens="want",
        kind="measure_below",
        measure="resolution_rate",
        threshold=0.85,
        emails=["owner@example.com"],
    )

    assert alerts.disable_for_topics(observe_project, [refunds.id], "topic_hidden") == 1
    monitor.refresh_from_db()
    assert monitor.is_mute is True
    assert monitor.logs[-1]["event"] == "topic_hidden"

    assert alerts.restore_for_topics(observe_project, [refunds.id]) == 1
    monitor.refresh_from_db()
    assert monitor.is_mute is False

    # A mute a person chose is not undone by an unhide.
    UserAlertMonitor.objects.filter(id=monitor.id).update(is_mute=True, logs=[])
    assert alerts.restore_for_topics(observe_project, [refunds.id]) == 0
