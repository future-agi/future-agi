"""Anomaly detection alerts: the worker judges the value against the metric's
own recent range and alerts once per departure, with a silent first judgement.

DB-backed monitors with ClickHouse mocked, and one read of a real ClickHouse.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone

from tracer.models.monitor import (
    MonitorMetricTypeChoices,
    UserAlertMonitor,
    UserAlertMonitorLog,
)
from tracer.tests.test_monitor_metrics_integration import _seed_spans, _span
from tracer.utils import monitor as monitor_mod
from tracer.utils.monitor import _process_monitor

pytestmark = pytest.mark.django_db

NOW = datetime(2026, 12, 20, 12, 20, tzinfo=UTC)
QUIET = [100.0, 102.0, 98.0, 101.0, 99.0, 100.0, 100.0]


@pytest.fixture
def sent():
    """Every notification the worker sends, by the text it carries."""
    messages: list[str] = []
    with mock.patch.object(
        monitor_mod,
        "_send_alert_email",
        side_effect=lambda _monitor, message, _type: messages.append(message),
    ):
        yield messages


@pytest.fixture
def anomaly_monitor(user_alert_monitor):
    """As v1.68.0 saved it: an anomaly alert that was checked, never judged."""
    UserAlertMonitor.objects.filter(pk=user_alert_monitor.pk).update(
        metric_type="span_response_time",
        threshold_type="anomaly_detection",
        critical_threshold_value=None,
        warning_threshold_value=None,
        alert_frequency=60,
        slack_webhook_url=None,
        last_checked_at=NOW - timedelta(days=30),
        last_evaluation_state="",
        last_evaluation_at=None,
    )
    user_alert_monitor.refresh_from_db()
    return user_alert_monitor


def _check(monitor, value, history=QUIET, now=NOW):
    """One scheduled check: the value, then one value per past hour."""
    # Hours are aligned to the epoch; the newest whole one ends at 11:00.
    newest = (now - timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    rows = [
        {
            "timestamp": (newest - timedelta(hours=n)).replace(tzinfo=None),
            "value": past,
        }
        for n, past in enumerate(reversed(history), start=1)
    ]
    service = mock.MagicMock()
    service.execute_ch_query.side_effect = [
        SimpleNamespace(data=[{"value": value}]),
        SimpleNamespace(data=rows[::-1]),
    ]
    monitor.refresh_from_db()
    with mock.patch.object(monitor_mod, "AnalyticsQueryService", return_value=service):
        _process_monitor(monitor, now)
    monitor.refresh_from_db()
    return service


def test_a_dormant_alert_learns_first_and_alerts_from_the_next_check(
    anomaly_monitor, sent
):
    # Production has such alerts that were never judged: starting them must
    # not send one message each at the same minute.
    _check(anomaly_monitor, 500.0)
    assert sent == []
    assert UserAlertMonitorLog.objects.count() == 0
    assert anomaly_monitor.last_evaluation_at == NOW
    assert anomaly_monitor.last_evaluation_state == ""

    _check(anomaly_monitor, 500.0, now=NOW + timedelta(hours=1))
    log = UserAlertMonitorLog.objects.get()
    assert log.type == "critical"
    assert "is outside its expected range" in log.message
    assert sent == [log.message]
    assert anomaly_monitor.last_evaluation_state == "anomaly"


def test_one_alert_per_departure_from_the_usual_range(anomaly_monitor, sent):
    def check(value, hours):
        _check(anomaly_monitor, value, now=NOW + timedelta(hours=hours))
        return len(sent), anomaly_monitor.last_evaluation_state

    assert check(100.0, 0) == (0, "normal")
    assert check(500.0, 1) == (1, "anomaly")
    # Still outside: no new message at every check.
    assert check(510.0, 2) == (1, "anomaly")
    assert check(520.0, 3) == (1, "anomaly")
    assert check(101.0, 4) == (1, "normal")
    assert check(480.0, 5) == (2, "anomaly")
    # Not judged for a while (muted, or no data): a new departure.
    assert check(480.0, 12) == (3, "anomaly")


@pytest.mark.parametrize(
    "operator, value, alerts",
    [
        ("greater_than", 500.0, 1),
        ("greater_than", 5.0, 0),
        ("less_than", 5.0, 1),
        ("less_than", 500.0, 0),
        # The band is at least 3 x 5% of the average wide.
        ("greater_than", 114.0, 0),
        ("greater_than", 116.0, 1),
    ],
)
def test_only_the_watched_side_alerts(anomaly_monitor, sent, operator, value, alerts):
    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        threshold_operator=operator,
        last_evaluation_state="normal",
        last_evaluation_at=NOW - timedelta(hours=1),
    )
    _check(anomaly_monitor, value)
    assert len(sent) == alerts


def test_too_little_history_never_alerts_and_the_first_enough_one_is_silent(
    anomaly_monitor, sent
):
    _check(anomaly_monitor, 500.0, history=[100.0, None, 101.0])
    assert anomaly_monitor.last_evaluation_state == "insufficient_history"
    _check(anomaly_monitor, 500.0, history=[], now=NOW + timedelta(hours=1))
    assert anomaly_monitor.last_evaluation_state == "insufficient_history"
    _check(anomaly_monitor, 500.0, history=[100.0] * 3, now=NOW + timedelta(hours=2))
    assert anomaly_monitor.last_evaluation_state == ""
    assert sent == []


def test_no_data_in_the_window_is_not_judged(anomaly_monitor, sent):
    _check(anomaly_monitor, None)
    assert anomaly_monitor.last_evaluation_state == ""
    assert anomaly_monitor.last_evaluation_at == NOW
    assert sent == []


def test_periods_without_spend_are_no_history(anomaly_monitor):
    # The current value of a period without tokens is "no data", and so is its
    # bucket of the series: it must not pull the average down either.
    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        metric_type="token_usage"
    )
    _check(anomaly_monitor, 100.0, history=[None, None, 100.0, None, 100.0])
    assert anomaly_monitor.last_evaluation_state == "insufficient_history"


def test_history_ends_before_the_window_being_judged(anomaly_monitor):
    service = _check(anomaly_monitor, 100.0)
    value_params, history_params = (
        call.args[1] for call in service.execute_ch_query.call_args_list
    )
    window_start = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    assert value_params["start_time"] == window_start
    assert history_params["end_time"] == datetime(2026, 12, 20, 11)
    assert history_params["start_time"] == datetime(2026, 12, 20, 4)
    assert history_params["freq_seconds"] == 3600


@pytest.mark.parametrize(
    # A 30-day total is judged from the days before it: 7 totals span 36 days.
    "metric_type, window_days, history_days",
    [("daily_cost", 1, 7), ("monthly_tokens_spent", 30, 36)],
)
def test_trailing_metrics_are_judged_against_whole_past_days(
    anomaly_monitor, metric_type, window_days, history_days
):
    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        metric_type=metric_type, alert_frequency=5
    )
    service = _check(anomaly_monitor, 10.0, history=[])
    params = service.execute_ch_query.call_args_list[1].args[1]
    assert params["freq_seconds"] == 86400
    window_start = (NOW - timedelta(days=window_days)).replace(tzinfo=None)
    assert params["end_time"] <= window_start
    assert params["end_time"] - params["start_time"] == timedelta(days=history_days)


def test_a_mute_during_the_check_sends_nothing_and_leaves_the_state(
    anomaly_monitor, sent
):
    before = NOW - timedelta(hours=1)
    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        is_mute=True, last_evaluation_state="normal", last_evaluation_at=before
    )
    _check(anomaly_monitor, 500.0)
    assert sent == []
    assert anomaly_monitor.last_evaluation_state == "normal"
    assert anomaly_monitor.last_evaluation_at == before


def test_a_retried_check_sends_once(anomaly_monitor, sent):
    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        last_evaluation_state="normal", last_evaluation_at=NOW - timedelta(hours=1)
    )
    real_filter = UserAlertMonitor.objects.filter

    def fail_on_state(*args, **kwargs):
        if "updated_at" in kwargs:
            raise RuntimeError("database went away")
        return real_filter(*args, **kwargs)

    with mock.patch.object(UserAlertMonitor.objects, "filter", fail_on_state):
        with pytest.raises(RuntimeError):
            _check(anomaly_monitor, 500.0)
    _check(anomaly_monitor, 500.0)
    assert len(sent) == 1
    assert UserAlertMonitorLog.objects.count() == 1
    assert anomaly_monitor.last_evaluation_state == "anomaly"


def test_a_rule_edited_during_the_check_keeps_its_new_start(anomaly_monitor):
    real = monitor_mod.judge_anomaly

    def edited_meanwhile(monitor, *args):
        # A save, as the edit endpoint does it: it moves updated_at.
        other = UserAlertMonitor.objects.get(pk=monitor.pk)
        other.threshold_operator = "less_than"
        other.save()
        return real(monitor, *args)

    with mock.patch.object(monitor_mod, "judge_anomaly", edited_meanwhile):
        _check(anomaly_monitor, 100.0)
    assert anomaly_monitor.threshold_operator == "less_than"
    assert anomaly_monitor.last_evaluation_at is None


@pytest.mark.integration
def test_anomaly_alert_fires_on_real_clickhouse_data(anomaly_monitor, sent):
    from tracer.services.clickhouse.client import get_clickhouse_client

    now = timezone.now().replace(microsecond=0)
    naive = now.replace(tzinfo=None)
    rows = []
    for hours_ago in range(1, 12):
        at = naive - timedelta(hours=hours_ago, minutes=5)
        rows += [
            _span(
                str(anomaly_monitor.project_id),
                latency_ms=latency,
                start_time=at,
                created_at=at,
            )
            for latency in (95, 105)
        ]
    slow = naive - timedelta(minutes=5)
    rows.append(
        _span(
            str(anomaly_monitor.project_id),
            latency_ms=5000,
            start_time=slow,
            created_at=slow,
        )
    )
    _seed_spans(get_clickhouse_client(), rows)

    UserAlertMonitor.objects.filter(pk=anomaly_monitor.pk).update(
        last_evaluation_state="normal", last_evaluation_at=now - timedelta(hours=1)
    )
    anomaly_monitor.refresh_from_db()
    assert anomaly_monitor.metric_type == MonitorMetricTypeChoices.SPAN_RESPONSE_TIME
    _process_monitor(anomaly_monitor, now)
    log = UserAlertMonitorLog.objects.get()
    assert "(5000.00) is outside its expected range" in log.message
    assert sent == [log.message]
