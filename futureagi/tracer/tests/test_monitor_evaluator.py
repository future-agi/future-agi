"""Alert evaluator behavior with ClickHouse mocked: value pass-through,
None-suppression, threshold firing, CH settings.
DB-backed (monitor rows), no real ClickHouse."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any, List, Optional
from unittest import mock

import pytest
from clickhouse_driver.errors import ErrorCodes, ServerException
from django.conf import settings
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from structlog.testing import capture_logs

from tfc.utils.error_codes import get_error_message
from tracer.models.monitor import MonitorMetricTypeChoices, UserAlertMonitorLog
from tracer.services.clickhouse.read_budget import ReadDeadlineExceeded
from tracer.utils import monitor as monitor_mod
from tracer.utils.monitor import (
    MONITOR_CH_SETTINGS,
    MONITOR_QUERY_TIMEOUT_MS,
    MONITOR_STATEMENT_SERVER_CAP_MS,
    MonitorConfigError,
    _get_metric_series,
    _get_metric_value,
    _process_monitor,
    _send_alert_email,
    build_monitor_ch_builder,
    get_interval_kind,
    process_monitor_task,
)

pytestmark = pytest.mark.django_db


def _fake_eval_config(output_value: Optional[str]) -> SimpleNamespace:
    return SimpleNamespace(
        eval_template=SimpleNamespace(config={"output": output_value})
    )


@pytest.mark.parametrize(
    "stored,expected",
    [("score", "SCORE"), ("Pass/Fail", "PASS_FAIL"), ("choices", "CHOICES")],
)
def test_eval_output_type_normalized_to_builder_key(
    user_alert_monitor, stored: str, expected: str
) -> None:
    # The template stores the EvalOutputType value; the builder branches on the
    # normalized key. A mismatch silently disables every eval monitor.
    user_alert_monitor.metric_type = "evaluation_metrics"
    user_alert_monitor.metric = "22222222-2222-2222-2222-222222222222"
    with mock.patch.object(
        monitor_mod.CustomEvalConfig.objects,
        "get",
        return_value=_fake_eval_config(stored),
    ):
        builder = build_monitor_ch_builder(user_alert_monitor)
    assert builder.eval_output_type == expected


def test_missing_eval_config_raises_config_error_at_builder(
    user_alert_monitor,
) -> None:
    # The raise lives in build_monitor_ch_builder so evaluator, graph and
    # preview all fail loud — not just the evaluator path.
    user_alert_monitor.metric_type = "evaluation_metrics"
    user_alert_monitor.metric = "22222222-2222-2222-2222-222222222222"
    with pytest.raises(MonitorConfigError):
        build_monitor_ch_builder(user_alert_monitor)


@pytest.mark.parametrize("output", ["float", "bogus"])
def test_unsupported_eval_output_raises_config_error(
    user_alert_monitor, output
) -> None:
    user_alert_monitor.metric_type = "evaluation_metrics"
    user_alert_monitor.metric = "22222222-2222-2222-2222-222222222222"
    user_alert_monitor.save()
    with mock.patch.object(
        monitor_mod.CustomEvalConfig.objects,
        "get",
        return_value=_fake_eval_config(output),
    ):
        with pytest.raises(MonitorConfigError):
            _get_metric_value(
                user_alert_monitor,
                timezone.now() - timedelta(hours=1),
                timezone.now(),
            )


def _ch_result(rows: List[dict]) -> SimpleNamespace:
    return SimpleNamespace(data=rows)


def _patch_ch(results: List[Any]) -> mock._patch:
    """Patch AnalyticsQueryService in the evaluator; each call pops a result.

    A result that is an Exception instance is raised instead of returned.
    """
    instance = mock.MagicMock()

    def _side_effect(*args: Any, **kwargs: Any) -> SimpleNamespace:
        if not results:
            raise AssertionError("unexpected extra CH call (stub list exhausted)")
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    instance.execute_ch_query.side_effect = _side_effect
    patcher = mock.patch.object(
        monitor_mod, "AnalyticsQueryService", return_value=instance
    )
    patcher.ch_instance = instance  # type: ignore[attr-defined]
    return patcher


@pytest.fixture(autouse=True)
def _mute_notifications():
    with (
        mock.patch.object(monitor_mod, "_send_alert_email"),
        mock.patch.object(monitor_mod, "_send_slack_notification"),
    ):
        yield


def test_metric_value_passthrough_and_ch_settings(user_alert_monitor) -> None:
    patcher = _patch_ch([_ch_result([{"value": 42.0}])])
    with patcher:
        now = timezone.now()
        value = _get_metric_value(user_alert_monitor, now - timedelta(hours=1), now)
    assert value == 42.0
    _, kwargs = patcher.ch_instance.execute_ch_query.call_args
    assert kwargs["timeout_ms"] == MONITOR_QUERY_TIMEOUT_MS
    assert kwargs["settings"] == MONITOR_CH_SETTINGS


def test_both_statements_of_a_check_carry_server_limits(user_alert_monitor) -> None:
    """The limits reach ClickHouse: a statement may use the application read
    policy's memory ceiling and run for minutes, and both statements of a check
    end inside the time limit of its task."""
    from tracer.services.clickhouse.application_read_policy import (
        application_read_context,
        application_read_settings,
    )

    _set_percentage_change(user_alert_monitor, "greater_than", 50)
    patcher = _patch_ch(
        [
            _ch_result([{"value": 1.0}]),
            _ch_result([{"mean": 1.0, "stddev": 0.0}]),
        ]
    )
    with patcher:
        _process_monitor(user_alert_monitor, timezone.now())
    calls = patcher.ch_instance.execute_ch_query.call_args_list
    assert len(calls) == 2
    for call in calls:
        with application_read_context(
            execution_cap_ms=call.kwargs["server_execution_cap_ms"]
        ):
            sent = application_read_settings(call.kwargs["settings"])
        assert sent["max_execution_time"] == MONITOR_STATEMENT_SERVER_CAP_MS / 1000
        assert sent["max_execution_time"] >= 600
        assert (
            2 * sent["max_execution_time"]
            < process_monitor_task._metadata["time_limit"]
        )
        assert sent["timeout_overflow_mode"] == "throw"
        assert (
            sent["max_memory_usage"]
            == settings.CLICKHOUSE_APPLICATION_READ_MAX_MEMORY_BYTES
        )


def test_anomaly_series_statement_carries_server_limits(user_alert_monitor) -> None:
    """The anomaly history read (_get_metric_series) receives the same
    server_execution_cap_ms as the value and historical-stats statements."""
    from tracer.services.clickhouse.application_read_policy import (
        application_read_context,
        application_read_settings,
    )

    user_alert_monitor.threshold_type = "anomaly_detection"
    user_alert_monitor.critical_threshold_value = None
    user_alert_monitor.warning_threshold_value = None
    user_alert_monitor.save()

    now = timezone.now()
    direct_patcher = _patch_ch([_ch_result([])])
    with direct_patcher:
        _get_metric_series(user_alert_monitor, now - timedelta(hours=7), now, 3600)
    _, series_kwargs = direct_patcher.ch_instance.execute_ch_query.call_args
    assert series_kwargs["timeout_ms"] == MONITOR_QUERY_TIMEOUT_MS
    assert series_kwargs["server_execution_cap_ms"] == MONITOR_STATEMENT_SERVER_CAP_MS
    assert series_kwargs["settings"] == MONITOR_CH_SETTINGS

    patcher = _patch_ch([_ch_result([{"value": 1.0}]), _ch_result([])])
    with patcher:
        _process_monitor(user_alert_monitor, now)
    calls = patcher.ch_instance.execute_ch_query.call_args_list
    assert len(calls) == 2
    for call in calls:
        assert call.kwargs["server_execution_cap_ms"] == MONITOR_STATEMENT_SERVER_CAP_MS
        with application_read_context(
            execution_cap_ms=call.kwargs["server_execution_cap_ms"]
        ):
            sent = application_read_settings(call.kwargs["settings"])
        assert sent["max_execution_time"] == MONITOR_STATEMENT_SERVER_CAP_MS / 1000
        assert (
            2 * sent["max_execution_time"]
            < process_monitor_task._metadata["time_limit"]
        )
        assert sent["timeout_overflow_mode"] == "throw"
        assert (
            sent["max_memory_usage"]
            == settings.CLICKHOUSE_APPLICATION_READ_MAX_MEMORY_BYTES
        )


def test_none_value_suppresses_thresholds(user_alert_monitor) -> None:
    with _patch_ch([_ch_result([{"value": None}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.count() == 0


def test_static_critical_fires(user_alert_monitor) -> None:
    # fixture: count_of_errors, static, greater_than, critical 0.1
    with _patch_ch([_ch_result([{"value": 5.0}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    log = UserAlertMonitorLog.objects.get()
    assert log.type == "critical"


def test_static_below_threshold_no_fire(user_alert_monitor) -> None:
    with _patch_ch([_ch_result([{"value": 0.05}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.count() == 0


def test_percentage_change_fires_on_deviation(user_alert_monitor) -> None:
    user_alert_monitor.threshold_type = "percentage_change"
    user_alert_monitor.critical_threshold_value = 50
    user_alert_monitor.save()
    # current 20 vs previous-period mean 10 -> critical threshold 10 * 1.5 = 15
    with _patch_ch(
        [
            _ch_result([{"value": 20.0}]),
            _ch_result([{"mean": 10.0, "stddev": 2.0}]),
        ]
    ):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.get().type == "critical"


def test_percentage_change_skips_without_history(user_alert_monitor) -> None:
    user_alert_monitor.threshold_type = "percentage_change"
    user_alert_monitor.save()
    with _patch_ch(
        [
            _ch_result([{"value": 20.0}]),
            _ch_result([{"mean": None, "stddev": None}]),
        ]
    ):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.count() == 0


# (operator, percent, previous-period mean, stddev, current value, expected).
# The threshold is the mean moved by percent of |mean|; the stddev must not
# matter. A zero mean (a clean baseline) gives a threshold of zero, so any move
# in the monitored direction breaches it, as before this change.
PERCENTAGE_CHANGE_CASES = [
    pytest.param("greater_than", 50, 100.0, 0.0, 101.0, "healthy", id="steady-101"),
    pytest.param("greater_than", 50, 100.0, 0.0, 149.0, "healthy", id="steady-149"),
    pytest.param("greater_than", 50, 100.0, 0.5, 101.0, "healthy", id="spread-101"),
    pytest.param("greater_than", 50, 100.0, 50.0, 160.0, "critical", id="rise-160"),
    pytest.param("greater_than", 0, 100.0, 10.0, 105.0, "critical", id="zero-percent"),
    pytest.param("less_than", 50, 100.0, 10.0, 60.0, "healthy", id="fall-60"),
    pytest.param("less_than", 50, 100.0, 10.0, 40.0, "critical", id="fall-40"),
    pytest.param(
        "greater_than", 50, 0.0, 0.0, 5.0, "critical", id="zero-baseline-rise"
    ),
    pytest.param("greater_than", 50, 0.0, 0.0, 0.0, "healthy", id="zero-baseline-flat"),
    pytest.param("less_than", 50, 0.0, 0.0, -1.0, "critical", id="zero-baseline-fall"),
    pytest.param(
        "greater_than", 50, -100.0, 10.0, -60.0, "healthy", id="negative-rise-quiet"
    ),
    pytest.param(
        "greater_than", 50, -100.0, 10.0, -40.0, "critical", id="negative-rise-fires"
    ),
    pytest.param(
        "less_than", 50, -100.0, 10.0, -120.0, "healthy", id="negative-fall-quiet"
    ),
    pytest.param(
        "less_than", 50, -100.0, 10.0, -160.0, "critical", id="negative-fall-fires"
    ),
]


def _set_percentage_change(monitor, operator: str, percent: float) -> None:
    monitor.threshold_type = "percentage_change"
    monitor.threshold_operator = operator
    monitor.critical_threshold_value = percent
    monitor.warning_threshold_value = None
    monitor.save()


@pytest.mark.parametrize(
    "operator,percent,mean,stddev,value,expected", PERCENTAGE_CHANGE_CASES
)
def test_percentage_change_threshold_is_percent_of_previous_period(
    user_alert_monitor,
    operator: str,
    percent: float,
    mean: float,
    stddev: float,
    value: float,
    expected: str,
) -> None:
    _set_percentage_change(user_alert_monitor, operator, percent)
    with _patch_ch(
        [
            _ch_result([{"value": value}]),
            _ch_result([{"mean": mean, "stddev": stddev}]),
        ]
    ):
        _process_monitor(user_alert_monitor, timezone.now())
    fired = list(UserAlertMonitorLog.objects.values_list("type", flat=True))
    assert fired == (["critical"] if expected == "critical" else [])


def test_daily_tokens_uses_trailing_day_window(user_alert_monitor) -> None:
    user_alert_monitor.metric_type = "daily_tokens_spent"
    user_alert_monitor.save()
    patcher = _patch_ch([_ch_result([{"value": 100}])])
    with patcher:
        now = timezone.now()
        _get_metric_value(user_alert_monitor, now - timedelta(hours=1), now)
    args, _ = patcher.ch_instance.execute_ch_query.call_args
    params = args[1]
    window = params["end_time"] - params["start_time"]
    assert timedelta(hours=23) < window <= timedelta(days=1)


def test_failure_raises_for_temporal_retry(user_alert_monitor) -> None:
    # _original_func skips the activity wrapper's close_old_connections(),
    # which would break the test transaction.
    task_fn = process_monitor_task._original_func
    with _patch_ch([RuntimeError("CH timeout")]):
        with pytest.raises(RuntimeError):
            task_fn(str(user_alert_monitor.id), timezone.now().isoformat())


def _stopped_at_the_time_limit() -> ReadDeadlineExceeded:
    # As AnalyticsQueryService raises it for a statement with an execution cap.
    stopped = ReadDeadlineExceeded("ClickHouse statement exceeded its execution cap")
    stopped.__cause__ = ServerException("stopped", ErrorCodes.TIMEOUT_EXCEEDED)
    return stopped


@pytest.mark.parametrize("stopped_statement", ["value", "history"])
def test_check_stopped_at_its_time_limit_changes_no_alert(
    user_alert_monitor, stopped_statement: str
) -> None:
    """No value was read, so nothing fires, nothing is added to or resolved in
    the alert log, and the check waits for its next turn without a retry."""
    _set_percentage_change(user_alert_monitor, "greater_than", 50)
    open_entry = UserAlertMonitorLog.objects.create(
        alert=user_alert_monitor, type="critical", message="an earlier alert"
    )
    results: list[Any] = [_stopped_at_the_time_limit()]
    if stopped_statement == "history":
        results.insert(0, _ch_result([{"value": 1_000_000.0}]))
    patcher = _patch_ch(results)
    with patcher, capture_logs() as logs:
        process_monitor_task._original_func(
            str(user_alert_monitor.id), timezone.now().isoformat()
        )
    assert results == []
    skipped = [e for e in logs if e["event"] == "monitor_check_not_evaluated"]
    assert [e["retry"] for e in skipped] == [False]
    assert skipped[0]["error_code"] == ErrorCodes.TIMEOUT_EXCEEDED
    open_entry.refresh_from_db()
    assert not open_entry.resolved
    assert UserAlertMonitorLog.objects.count() == 1
    monitor_mod._send_alert_email.assert_not_called()
    monitor_mod._send_slack_notification.assert_not_called()


@pytest.mark.parametrize(
    "alert_frequency,error",
    [
        # The next check is a day away: the task's retries read this window.
        pytest.param(1440, _stopped_at_the_time_limit(), id="daily-time-limit"),
        # Pressure on the server can pass within the retries.
        pytest.param(
            5,
            ServerException("memory", ErrorCodes.MEMORY_LIMIT_EXCEEDED),
            id="memory",
        ),
        pytest.param(
            5,
            ServerException("busy", ErrorCodes.TOO_MANY_SIMULTANEOUS_QUERIES),
            id="too-many-queries",
        ),
    ],
)
def test_check_that_may_pass_on_a_retry_raises_without_an_alert(
    user_alert_monitor, alert_frequency: int, error: Exception
) -> None:
    user_alert_monitor.alert_frequency = alert_frequency
    user_alert_monitor.save()
    with _patch_ch([error]), capture_logs() as logs:
        with pytest.raises(type(error)):
            process_monitor_task._original_func(
                str(user_alert_monitor.id), timezone.now().isoformat()
            )
    skipped = [e for e in logs if e["event"] == "monitor_check_not_evaluated"]
    assert [e["retry"] for e in skipped] == [True]
    assert UserAlertMonitorLog.objects.count() == 0


def test_missing_eval_config_returns_without_retry(
    user_alert_monitor,
) -> None:
    user_alert_monitor.metric_type = "evaluation_metrics"
    user_alert_monitor.metric = "99999999-9999-9999-9999-999999999999"
    user_alert_monitor.save()
    task_fn = process_monitor_task._original_func
    with _patch_ch([]):
        # Must return (no raise): misconfiguration is permanent, retrying is noise.
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())


def test_invalid_filters_are_non_retryable(user_alert_monitor) -> None:
    # A stored filter the builder rejects must become a non-retryable
    # MonitorConfigError (build_monitor_ch_builder wraps the ValueError), so the
    # task returns instead of raising and Temporal-retrying forever.
    user_alert_monitor.filters = {
        "span_attributes_filters": [
            {
                "column_id": "x",
                "filter_config": {
                    "col_type": "SPAN_ATTRIBUTE",
                    "filter_type": "text",
                    "filter_op": "nonsense_op",
                    "filter_value": "v",
                },
            }
        ]
    }
    user_alert_monitor.save()
    task_fn = process_monitor_task._original_func
    with _patch_ch([]):  # must fail before any CH call
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    assert UserAlertMonitorLog.objects.count() == 0


def test_invalid_observation_type_filter_raises_config_error(
    user_alert_monitor,
) -> None:
    # Non-list/non-str observation_type is a permanent misconfig: the builder's
    # ValueError must surface as MonitorConfigError, not silently drop the filter.
    user_alert_monitor.filters = {"observation_type": 123}
    with pytest.raises(MonitorConfigError):
        build_monitor_ch_builder(user_alert_monitor)


@pytest.mark.parametrize("metric_type", MonitorMetricTypeChoices.values)
def test_projectless_monitor_raises_config_error_at_builder(
    user_alert_monitor, metric_type: str
) -> None:
    # Production: monitors with a NULL project bound ``project_id = 'None'``
    # and failed in ClickHouse (Code 376) on every run. The guard runs before
    # the eval-config lookup, so every metric type reports the missing project.
    user_alert_monitor.project = None
    user_alert_monitor.metric_type = metric_type
    if metric_type == MonitorMetricTypeChoices.EVALUATION_METRICS:
        user_alert_monitor.metric = "22222222-2222-2222-2222-222222222222"
    with pytest.raises(MonitorConfigError) as exc_info:
        build_monitor_ch_builder(user_alert_monitor)
    assert str(exc_info.value) == get_error_message("MONITOR_PROJECT_REQUIRED")


@pytest.mark.parametrize(
    "metric_type,filters",
    [
        ("count_of_errors", {}),
        ("error_rates_for_function_calling", {"observation_type": "tool"}),
        ("daily_tokens_spent", {}),
    ],
)
def test_projectless_monitor_is_skipped_without_ch_or_retry(
    user_alert_monitor, metric_type: str, filters: dict
) -> None:
    # The three production metric types that failed hourly with Code 376.
    user_alert_monitor.project = None
    user_alert_monitor.metric_type = metric_type
    user_alert_monitor.filters = filters
    user_alert_monitor.save()
    task_fn = process_monitor_task._original_func
    patcher = _patch_ch([])  # any CH call raises
    with patcher, capture_logs() as records:
        # Returns (no raise, so no Temporal retry) before any CH statement.
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    patcher.ch_instance.execute_ch_query.assert_not_called()
    skipped = [r for r in records if r["event"] == "monitor_misconfigured"]
    assert [r["monitor_id"] for r in skipped] == [str(user_alert_monitor.id)]
    assert UserAlertMonitorLog.objects.count() == 0


def test_deleted_monitor_returns_quietly() -> None:
    task_fn = process_monitor_task._original_func
    with _patch_ch([]):  # no CH call may happen for a missing monitor
        task_fn("99999999-9999-9999-9999-999999999999", timezone.now().isoformat())
    assert UserAlertMonitorLog.objects.count() == 0


def test_notification_helpers_receive_alert_args(user_alert_monitor) -> None:
    with mock.patch.object(monitor_mod, "_send_alert_email") as email_mock:
        with _patch_ch([_ch_result([{"value": 5.0}])]):
            _process_monitor(user_alert_monitor, timezone.now())
    args, _ = email_mock.call_args
    assert args[0] == user_alert_monitor
    assert "breached the critical threshold" in args[1]
    assert args[2] == "critical"


@override_settings(APP_BASE_URL="https://app.eu.futureagi.com")
def test_alert_email_button_links_to_this_deployment(user_alert_monitor) -> None:
    user_alert_monitor.notification_emails = ["alerts@example.com"]
    user_alert_monitor.save(update_fields=["notification_emails"])
    mail.outbox.clear()

    _send_alert_email(user_alert_monitor, "breached the critical threshold", "critical")

    assert len(mail.outbox) == 1
    alternative = mail.outbox[0].alternatives[0]
    html_body = (
        alternative.content if hasattr(alternative, "content") else alternative[0]
    )
    assert 'href="https://app.eu.futureagi.com/dashboard/alerts"' in html_body
    assert "Open monitor" in html_body
    assert 'href="/dashboard/alerts"' not in html_body
    assert "app.futureagi.com" not in html_body.replace("app.eu.futureagi.com", "")


@pytest.mark.parametrize(
    "metric_type,alert_frequency,expected",
    [
        ("count_of_errors", 30, "minute"),
        ("count_of_errors", 60, "hour"),
        ("count_of_errors", 60 * 25, "day"),
        ("daily_tokens_spent", 60, "day"),
        ("monthly_tokens_spent", 60, "month"),
    ],
)
def test_interval_kind_mapping(
    user_alert_monitor, metric_type: str, alert_frequency: int, expected: str
) -> None:
    user_alert_monitor.metric_type = metric_type
    user_alert_monitor.alert_frequency = alert_frequency
    assert get_interval_kind(user_alert_monitor) == expected


def test_graph_static_formats_ch_series(user_alert_monitor) -> None:
    from tracer.utils import monitor_graphs as graphs_mod

    user_alert_monitor.metric_type = "span_response_time"
    instance = mock.MagicMock()
    ts = timezone.now()
    instance.execute_ch_query.return_value = _ch_result(
        [{"timestamp": ts, "value": 3}, {"timestamp": ts, "value": None}]
    )
    with mock.patch.object(graphs_mod, "AnalyticsQueryService", return_value=instance):
        data = graphs_mod.get_static_metric_graph_data(user_alert_monitor)
    assert data == [
        {"timestamp": ts.isoformat(), "value": 3},
        {"timestamp": ts.isoformat(), "value": 0},
    ]


def test_percentage_graph_alert_bars_use_evaluator_band(user_alert_monitor) -> None:
    # The alert bars must be coloured by the evaluator's own historical stats
    # (build_historical_stats_query), not a divergent per-bucket rolling stddev,
    # so the preview reflects real firing.
    from tracer.utils import monitor_graphs as graphs_mod

    user_alert_monitor.metric_type = "span_response_time"
    user_alert_monitor.threshold_type = "percentage_change"
    user_alert_monitor.threshold_operator = "greater_than"
    user_alert_monitor.critical_threshold_value = 0
    user_alert_monitor.warning_threshold_value = None
    user_alert_monitor.save()

    ts = timezone.now()
    instance = mock.MagicMock()
    # First CH call = time series (one high bucket); second = evaluator stats.
    instance.execute_ch_query.side_effect = [
        _ch_result([{"timestamp": ts, "value": 1000.0}]),
        _ch_result([{"mean": 100.0, "stddev": 10.0}]),  # per-row band
    ]
    with mock.patch.object(graphs_mod, "AnalyticsQueryService", return_value=instance):
        out = graphs_mod.get_percentage_change_metric_graph_data(user_alert_monitor)

    # A second CH query (the evaluator's historical stats) was issued.
    assert instance.execute_ch_query.call_count == 2
    # 1000 > 100 * (1 + 0/100) = 100 -> critical, using the evaluator's mean.
    assert out["alert_bar_data"][-1]["status"] == "critical"


@pytest.mark.parametrize(
    "operator,percent,mean,stddev,value,expected", PERCENTAGE_CHANGE_CASES
)
def test_percentage_graph_alert_bar_matches_evaluator_threshold(
    user_alert_monitor,
    operator: str,
    percent: float,
    mean: float,
    stddev: float,
    value: float,
    expected: str,
) -> None:
    # Same table as the evaluator test: the bar colour for a bucket is what
    # the evaluator would fire for that value.
    from tracer.utils import monitor_graphs as graphs_mod

    user_alert_monitor.metric_type = "span_response_time"
    _set_percentage_change(user_alert_monitor, operator, percent)

    instance = mock.MagicMock()
    instance.execute_ch_query.side_effect = [
        _ch_result([{"timestamp": timezone.now(), "value": value}]),
        _ch_result([{"mean": mean, "stddev": stddev}]),
    ]
    with mock.patch.object(graphs_mod, "AnalyticsQueryService", return_value=instance):
        out = graphs_mod.get_percentage_change_metric_graph_data(user_alert_monitor)

    assert [bar["status"] for bar in out["alert_bar_data"]] == [expected]


# --- Static threshold operators & tiers ---------------------------------------


def test_static_less_than_fires(user_alert_monitor) -> None:
    # less_than spend-style monitor: value below threshold fires.
    user_alert_monitor.threshold_operator = "less_than"
    user_alert_monitor.critical_threshold_value = 100
    user_alert_monitor.save()
    with _patch_ch([_ch_result([{"value": 40.0}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.get().type == "critical"


def test_static_less_than_above_threshold_no_fire(user_alert_monitor) -> None:
    user_alert_monitor.threshold_operator = "less_than"
    user_alert_monitor.critical_threshold_value = 100
    user_alert_monitor.save()
    with _patch_ch([_ch_result([{"value": 500.0}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.count() == 0


def test_static_warning_tier_fires_when_critical_not_breached(
    user_alert_monitor,
) -> None:
    user_alert_monitor.critical_threshold_value = 100
    user_alert_monitor.warning_threshold_value = 10
    user_alert_monitor.save()
    with _patch_ch([_ch_result([{"value": 50.0}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.get().type == "warning"


def test_static_critical_wins_over_warning(user_alert_monitor) -> None:
    user_alert_monitor.critical_threshold_value = 100
    user_alert_monitor.warning_threshold_value = 10
    user_alert_monitor.save()
    with _patch_ch([_ch_result([{"value": 500.0}])]):
        _process_monitor(user_alert_monitor, timezone.now())
    assert UserAlertMonitorLog.objects.get().type == "critical"


def test_monthly_tokens_uses_trailing_month_window(user_alert_monitor) -> None:
    user_alert_monitor.metric_type = "monthly_tokens_spent"
    user_alert_monitor.save()
    patcher = _patch_ch([_ch_result([{"value": 100}])])
    with patcher:
        now = timezone.now()
        _get_metric_value(user_alert_monitor, now - timedelta(hours=1), now)
    args, _ = patcher.ch_instance.execute_ch_query.call_args
    params = args[1]
    window = params["end_time"] - params["start_time"]
    assert timedelta(days=29) < window <= timedelta(days=30)


# --- check_alerts scheduler ---------------------------------------------------


def _make_monitor(user_alert_monitor, **kw):
    from tracer.models.monitor import UserAlertMonitor

    m = UserAlertMonitor.objects.create(
        organization=user_alert_monitor.organization,
        workspace=user_alert_monitor.workspace,
        project=user_alert_monitor.project,
        name=kw.pop("name", "m2"),
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        is_mute=kw.pop("is_mute", False),
        **kw,
    )
    return m


def test_check_alerts_dispatches_due_and_stamps(user_alert_monitor) -> None:
    # last_checked_at is NULL -> due; must be stamped and dispatched.
    assert user_alert_monitor.last_checked_at is None
    with mock.patch.object(monitor_mod.process_monitor_task, "apply_async") as start:
        monitor_mod.check_alerts._original_func()
    assert start.call_count == 1
    assert start.call_args.kwargs["args"][0] == user_alert_monitor.id
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.last_checked_at is not None


def test_check_alerts_skips_recently_checked(user_alert_monitor) -> None:
    user_alert_monitor.last_checked_at = timezone.now()
    user_alert_monitor.save()
    with mock.patch.object(monitor_mod.process_monitor_task, "apply_async") as start:
        monitor_mod.check_alerts._original_func()
    assert start.call_count == 0


def test_check_alerts_redispatches_stale(user_alert_monitor) -> None:
    # Checked longer than alert_frequency (60 min) ago -> due again.
    user_alert_monitor.last_checked_at = timezone.now() - timedelta(minutes=61)
    user_alert_monitor.save()
    with mock.patch.object(monitor_mod.process_monitor_task, "apply_async") as start:
        monitor_mod.check_alerts._original_func()
    assert start.call_count == 1


def test_check_alerts_skips_muted(user_alert_monitor) -> None:
    user_alert_monitor.is_mute = True
    user_alert_monitor.save()
    with mock.patch.object(monitor_mod.process_monitor_task, "apply_async") as start:
        monitor_mod.check_alerts._original_func()
    assert start.call_count == 0


def test_check_alerts_one_bad_dispatch_does_not_drop_rest(
    user_alert_monitor,
) -> None:
    m2 = _make_monitor(user_alert_monitor)
    calls = []

    def _start(*, args, **_options):
        calls.append(args[0])
        if len(calls) == 1:
            raise RuntimeError("queue down")

    with mock.patch.object(
        monitor_mod.process_monitor_task, "apply_async", side_effect=_start
    ):
        monitor_mod.check_alerts._original_func()  # must not raise
    assert set(calls) == {user_alert_monitor.id, m2.id}


def test_check_alerts_starts_one_check_at_a_time_per_monitor(
    user_alert_monitor,
) -> None:
    """A monitor's checks share one task id, and a start is refused while a
    check of it is open. The refused monitor stays due; others still start."""
    from temporalio.common import WorkflowIDConflictPolicy
    from temporalio.exceptions import WorkflowAlreadyStartedError

    before = timezone.now() - timedelta(minutes=61)
    m2 = _make_monitor(user_alert_monitor, last_checked_at=before)
    user_alert_monitor.last_checked_at = before
    user_alert_monitor.save()
    started = {}

    def _start(*, args, task_id, id_conflict_policy):
        assert id_conflict_policy == WorkflowIDConflictPolicy.FAIL
        started[args[0]] = task_id
        if args[0] == user_alert_monitor.id:
            raise WorkflowAlreadyStartedError(f"task-{task_id}", "TaskRunnerWorkflow")

    with (
        mock.patch.object(
            monitor_mod.process_monitor_task, "apply_async", side_effect=_start
        ),
        capture_logs() as logs,
    ):
        monitor_mod.check_alerts._original_func()
        first = dict(started)
        # Still due, so the next run asks again, with the same task id.
        monitor_mod.check_alerts._original_func()
    assert first == {
        monitor.id: f"process_monitor_task-{monitor.id}"
        for monitor in (user_alert_monitor, m2)
    }
    assert started == first
    events = [entry["event"] for entry in logs]
    assert events.count("monitor_check_still_running") == 2
    assert "monitor_dispatch_failed" not in events
    user_alert_monitor.refresh_from_db()
    m2.refresh_from_db()
    assert user_alert_monitor.last_checked_at == before
    assert m2.last_checked_at > before


@pytest.mark.parametrize(
    "metric_type,alert_frequency,expected_window",
    [
        (MonitorMetricTypeChoices.DAILY_COST, 60, timedelta(days=1)),
        (MonitorMetricTypeChoices.DAILY_TOKENS_SPENT, 60, timedelta(days=1)),
        (MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT, 60, timedelta(days=30)),
        (MonitorMetricTypeChoices.COUNT_OF_ERRORS, 15, timedelta(minutes=15)),
    ],
)
def test_alert_log_records_measured_metric_window(
    user_alert_monitor,
    metric_type: str,
    alert_frequency: int,
    expected_window: timedelta,
) -> None:
    """Daily/monthly monitors record their trailing 1d/30d window on the log."""
    user_alert_monitor.metric_type = metric_type
    user_alert_monitor.alert_frequency = alert_frequency
    user_alert_monitor.save()

    now = timezone.now()
    with _patch_ch([_ch_result([{"value": 5.0}])]):
        _process_monitor(user_alert_monitor, now)

    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.time_window_end == now
    assert log.time_window_start == now - expected_window
