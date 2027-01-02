"""Topic alert words: an above-the-line alert reads "back above" on a rate
where higher is better and "rises above" on one where higher is worse (a
falls-short topic's Ended badly), and a count goal alert is stored on the
topic's volume, not the rate the page was showing."""

from __future__ import annotations

import pytest

from tracer.models.monitor import UserAlertMonitor
from tracer.services.topics import alerts
from tracer.tests._topics import live, switch_on, topic
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)

SLACK = "https://hooks.slack.com/services/T000/B000/topics-fixture"


def test_above_reads_by_the_measure_direction():
    assert alerts.above_word("resolution_rate") == "back above"
    assert alerts.above_word("ended_badly") == "rises above"
    # An id the measures don't know reads as a rate where higher is better.
    assert alerts.above_word("topic_volume") == "back above"


def test_alert_names_follow_the_measure_direction():
    assert (
        alerts.alert_name(
            "measure_above",
            topic_name="Said it was done",
            measure="ended_badly",
            threshold=0.35,
        )
        == "Topic · Said it was done · ended badly rises above 35%"
    )
    assert (
        alerts.alert_name(
            "measure_below",
            topic_name="Said it was done",
            measure="ended_badly",
            threshold=0.2,
        )
        == "Topic · Said it was done · ended badly back below 20%"
    )
    assert (
        alerts.alert_name(
            "measure_above",
            topic_name="Refund status",
            measure="resolution_rate",
            threshold=0.9,
        )
        == "Topic · Refund status · resolution rate back above 90%"
    )


@pytest.mark.django_db
def test_count_alert_is_stored_on_the_topic_volume(
    _keep_service_state, settings, monkeypatch, observe_project
):
    switch_on(settings, monkeypatch)
    live(observe_project)
    short = topic(observe_project, "Said it was done", lens="short")

    monitor = alerts.save_alert(
        observe_project,
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        user=None,
        topic=short,
        lens="short",
        kind="volume_below",
        measure="resolution_rate",
        threshold=650,
        slack_webhook_url=SLACK,
    )

    monitor = UserAlertMonitor.objects.get(id=monitor.id)
    assert monitor.metric_type == "topic_volume"
    assert monitor.filters["measure"] == "topic_volume"
    assert monitor.name == "Topic · Said it was done · back under 650 sessions a day"
