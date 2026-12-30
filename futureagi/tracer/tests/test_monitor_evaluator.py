"""Alert evaluator behavior with ClickHouse mocked: value pass-through,
None-suppression, threshold firing, CH settings.
DB-backed (monitor rows), no real ClickHouse."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
    MonitorConfigError,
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
    """The limits reach ClickHouse: the application read policy keeps the
    memory cap and sends the execution cap, which ends before the next run of
    ``check_alerts`` 60 s later."""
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
        assert sent["max_execution_time"] == MONITOR_QUERY_TIMEOUT_MS / 1000 < 60
        assert sent["timeout_overflow_mode"] == "throw"
        assert sent["max_memory_usage"] == 8 * 1024**3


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


def test_content_filter_that_cannot_be_read_returns_without_retry(
    user_alert_monitor,
) -> None:
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    task_fn = process_monitor_task._original_func
    refusal = TrajectoryHydrationUnavailable("logical_v1_content_filter_unsupported")
    assert not refusal.retryable
    with mock.patch.object(monitor_mod, "_process_monitor", side_effect=refusal):
        with capture_logs() as logs:
            # A refusal that cannot succeed later is not retried.
            task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    assert any(entry["event"] == "monitor_content_filter_unavailable" for entry in logs)


def test_unanswerable_content_filter_is_recorded_on_the_monitor(
    user_alert_monitor,
) -> None:
    """The skipped check shows in the monitor's alert log as one warning,
    without a notification or a time window, and a repeat while it is
    unresolved adds nothing."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    code = "logical_attribute_unsupported:raw_attributes_filter"
    task_fn = process_monitor_task._original_func
    with (
        mock.patch.object(
            monitor_mod,
            "_process_monitor",
            side_effect=TrajectoryHydrationUnavailable(code),
        ),
        mock.patch.object(monitor_mod, "_send_webhook_notification") as webhook,
    ):
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "warning"
    assert not log.resolved
    assert log.message == monitor_mod._skipped_check_message(code)
    assert code in log.message
    assert log.time_window_start is None and log.time_window_end is None
    webhook.assert_not_called()
    monitor_mod._send_alert_email.assert_not_called()
    monitor_mod._send_slack_notification.assert_not_called()

    # Once the user resolves it, a check that is still skipped records again.
    log.resolved = True
    log.save(update_fields=["resolved"])
    with mock.patch.object(
        monitor_mod,
        "_process_monitor",
        side_effect=TrajectoryHydrationUnavailable(code),
    ):
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    unresolved = UserAlertMonitorLog.objects.filter(
        alert=user_alert_monitor, resolved=False
    )
    assert unresolved.count() == 1


def test_content_unavailable_while_the_query_runs_is_recorded(
    user_alert_monitor,
) -> None:
    """A compacted span in the window whose content cannot be rebuilt fails
    the statement itself; that check is recorded too, not only refusals
    raised while the filters compile."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    code = "logical_content_unavailable"
    task_fn = process_monitor_task._original_func
    patcher = _patch_ch([TrajectoryHydrationUnavailable(code)])
    with patcher:
        task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    patcher.ch_instance.execute_ch_query.assert_called_once()
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "warning"
    assert log.message == monitor_mod._skipped_check_message(code)


def test_paused_content_reads_skip_the_check_without_failing(
    user_alert_monitor,
) -> None:
    """Under the read kill switch the check is skipped for this cycle only:
    the task neither raises (no retries ending in a failed task) nor leaves
    a record that would keep the monitor flagged after reads resume."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    task_fn = process_monitor_task._original_func
    with mock.patch.object(
        monitor_mod,
        "_process_monitor",
        side_effect=TrajectoryHydrationUnavailable("kill_switch"),
    ):
        with capture_logs() as logs:
            task_fn(str(user_alert_monitor.id), timezone.now().isoformat())
    events = [entry["event"] for entry in logs]
    assert "monitor_content_reads_paused" in events
    assert "monitor_check_failed" not in events
    assert UserAlertMonitorLog.objects.count() == 0


def test_retryable_content_refusal_raises_for_temporal_retry(
    user_alert_monitor,
) -> None:
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryHydrationUnavailable,
    )

    task_fn = process_monitor_task._original_func
    refusal = TrajectoryHydrationUnavailable("items_not_yet_visible")
    assert refusal.retryable
    with mock.patch.object(monitor_mod, "_process_monitor", side_effect=refusal):
        with pytest.raises(TrajectoryHydrationUnavailable):
            task_fn(str(user_alert_monitor.id), timezone.now().isoformat())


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


@pytest.mark.parametrize("threshold_rule", ["earlier", "current"])
@pytest.mark.parametrize(
    "operator,percent,mean,stddev,value,expected", PERCENTAGE_CHANGE_CASES
)
def test_percentage_rule_agrees_for_both_threshold_rules(
    user_alert_monitor,
    threshold_rule: str,
    operator: str,
    percent: float,
    mean: float,
    stddev: float,
    value: float,
    expected: str,
) -> None:
    # Worker, graph and threshold preview judge a percentage-change alert by
    # the same percent-of-mean rule, whatever threshold_rule it was saved with.
    from tracer.utils import monitor_graphs as graphs_mod
    from tracer.utils.monitor_preview import get_threshold_preview

    user_alert_monitor.metric_type = "span_response_time"
    user_alert_monitor.threshold_rule = threshold_rule
    user_alert_monitor.auto_threshold_time_window = 60
    _set_percentage_change(user_alert_monitor, operator, percent)
    sign = 1 if operator == "greater_than" else -1
    threshold = monitor_mod.percentage_change_threshold(mean, percent, sign)

    now = timezone.now()
    with (
        mock.patch.object(
            monitor_mod, "_get_historical_stats", return_value=(mean, stddev)
        ),
        mock.patch.object(monitor_mod, "_handle_alert_trigger") as trigger,
    ):
        monitor_mod._check_percentage_change_threshold(
            user_alert_monitor, value, now - timedelta(hours=1), now
        )
    worker_status = trigger.call_args.args[2] if trigger.called else "healthy"
    assert worker_status == expected
    if trigger.called:
        assert trigger.call_args.kwargs["threshold_value"] == threshold

    assert graphs_mod._bucket_status(user_alert_monitor, value, mean, sign) == expected

    preview_now = datetime(2026, 11, 16, 12, tzinfo=UTC)
    builder = mock.Mock()
    builder.build_time_series_query.return_value = ("SELECT series", {})
    builder.build_historical_stats_query.return_value = ("SELECT stats", {})
    with (
        mock.patch(
            "tracer.utils.monitor_preview._build_monitor_graph_ch_builder",
            return_value=builder,
        ),
        mock.patch("tracer.utils.monitor_preview.AnalyticsQueryService") as service,
    ):
        bucket = {"timestamp": preview_now - timedelta(hours=1), "value": value}
        service.return_value.execute_ch_query.side_effect = [
            _ch_result([bucket]),
            _ch_result([{"mean": mean, "stddev": stddev}]),
        ]
        result = get_threshold_preview(user_alert_monitor, now=preview_now)
    assert [point["status"] for point in result["series"]] == [expected]
    assert result["series"][0]["critical_threshold"] == threshold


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


# --- Content filters through the routed v2 builder ----------------------------


def _v2_monitor_routing() -> Any:
    # Preserve non-routing keys (connection config) from the real settings.
    return override_settings(
        CLICKHOUSE_V2={
            **settings.CLICKHOUSE_V2,
            "QUERY_TYPES_V2_PRIMARY": "",
            "QUERY_TYPES_V2_ONLY": "monitor_metrics",
            "QUERY_TYPES_SHADOW": "",
            "QUERY_TYPES_DISABLED": "",
        }
    )


def _normal_filter(column: str, op: str, value: Any) -> dict:
    # The shape an API client stores: a NORMAL column filter.
    return {
        "span_attributes_filters": [
            {
                "column_id": column,
                "filter_config": {
                    "col_type": "NORMAL",
                    "filter_type": "text",
                    "filter_op": op,
                    "filter_value": value,
                },
            }
        ]
    }


def _run_with_read_state(monitor, state, ch_results: list[Any]) -> mock.MagicMock:
    """Run the monitor task through the routed v2 builder in a compacted
    scope with ``state`` pinned; return the stubbed query service."""
    from tracer.services.clickhouse.v2 import trajectory_sql
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        pinned_read_state,
    )

    task_fn = process_monitor_task._original_func
    patcher = _patch_ch(ch_results)
    with (
        _v2_monitor_routing(),
        pinned_read_state(state),
        trajectory_sql.pinned_compacted_scope(True),
        patcher,
    ):
        task_fn(str(monitor.id), timezone.now().isoformat())
    return patcher.ch_instance


def test_content_filter_monitor_is_evaluated_on_the_logical_content(
    user_alert_monitor,
) -> None:
    """A stored "input contains" filter compiles to the logical text instead
    of being refused, so the monitor is checked and fires as usual."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
    )

    user_alert_monitor.filters = _normal_filter("input", "contains", "refund")
    user_alert_monitor.save()
    ch = _run_with_read_state(
        user_alert_monitor,
        TrajectoryReadState.READY,
        [_ch_result([{"value": 5.0}])],
    )
    ch.execute_ch_query.assert_called_once()
    (query, params), _ = ch.execute_ch_query.call_args
    assert "payload_envelope" in query
    assert "refund" in params.values()
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "critical"


def test_raw_attributes_filter_monitor_records_the_skip(user_alert_monitor) -> None:
    """No compiler rebuilds the raw attributes text: the filter still refuses,
    and the skipped check is recorded on the monitor before any query."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
    )

    code = "logical_attribute_unsupported:raw_attributes_filter"
    user_alert_monitor.filters = _normal_filter("attributes_extra", "contains", "x")
    user_alert_monitor.save()
    ch = _run_with_read_state(user_alert_monitor, TrajectoryReadState.READY, [])
    ch.execute_ch_query.assert_not_called()
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "warning"
    assert log.message == monitor_mod._skipped_check_message(code)


def test_content_filter_monitor_under_the_kill_switch_waits_for_the_next_check(
    user_alert_monitor,
) -> None:
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
    )

    user_alert_monitor.filters = _normal_filter("input", "contains", "refund")
    user_alert_monitor.save()
    # Returns: no raise, so no retries that end in a failed task.
    ch = _run_with_read_state(user_alert_monitor, TrajectoryReadState.KILLED, [])
    ch.execute_ch_query.assert_not_called()
    assert UserAlertMonitorLog.objects.count() == 0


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


# --- Anomaly detection --------------------------------------------------------

# Hourly monitor checked at 12:30: the window starts at 11:30, so the baseline
# is the seven whole hours 04:00-11:00.
ANOMALY_NOW = datetime(2026, 1, 10, 12, 30, tzinfo=UTC)


def _set_anomaly(monitor, operator: str = "greater_than", **fields: Any) -> None:
    monitor.threshold_type = "anomaly_detection"
    monitor.threshold_operator = operator
    monitor.critical_threshold_value = None
    monitor.warning_threshold_value = None
    for name, value in fields.items():
        setattr(monitor, name, value)
    monitor.save()


def _hourly_history(values: dict[int, float]) -> SimpleNamespace:
    """Time-series rows keyed by hour of ANOMALY_NOW's day (naive, as CH gives)."""
    return _ch_result(
        [
            {"timestamp": datetime(2026, 1, 10, hour, 0), "value": value}
            for hour, value in sorted(values.items())
        ]
    )


STEADY_TEN = dict.fromkeys(range(4, 11), 10.0)


def _run_anomaly(
    monitor, current: float | None, history: SimpleNamespace | None
) -> mock.MagicMock:
    """Check ``monitor`` at ANOMALY_NOW; return the webhook sender's mock."""
    results: list[Any] = [_ch_result([{"value": current}])]
    if history is not None:
        results.append(history)
    with (
        mock.patch.object(monitor_mod, "_send_webhook_notification") as webhook,
        _patch_ch(results),
    ):
        _process_monitor(monitor, ANOMALY_NOW)
    assert results == []
    monitor.refresh_from_db()
    return webhook


def test_anomaly_spike_fires_one_critical_alert(user_alert_monitor) -> None:
    # count_of_errors: mean 10, std 0, floor 1 -> band 10 +/- 3 * 1 = 7..13.
    _set_anomaly(user_alert_monitor)
    webhook = _run_anomaly(user_alert_monitor, 20.0, _hourly_history(STEADY_TEN))
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "critical"
    assert log.time_window_start == ANOMALY_NOW - timedelta(hours=1)
    assert log.time_window_end == ANOMALY_NOW
    assert (
        "(20.00) is outside its expected range (7.00 to 13.00; mean 10.00 over "
        "the last 7 periods)" in log.message
    )
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert user_alert_monitor.last_evaluation_at == ANOMALY_NOW
    args = webhook.call_args.args
    assert args[2] == "critical"
    assert args[3] == 20.0
    assert args[4] == pytest.approx(13.0)


def test_anomaly_drop_below_the_band_fires_on_the_lower_edge(
    user_alert_monitor,
) -> None:
    _set_anomaly(user_alert_monitor, operator="less_than")
    webhook = _run_anomaly(user_alert_monitor, 2.0, _hourly_history(STEADY_TEN))
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "critical"
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert webhook.call_args.args[4] == pytest.approx(7.0)


def test_anomaly_spend_baseline_leaves_out_periods_without_spend(
    user_alert_monitor,
) -> None:
    # NULL buckets (no spend) at 05, 07 and 09 are left out: the baseline is
    # four periods of 100, band 100 +/- 3 * 5% = 85..115, so 120 fires. As zeros
    # the mean would be 400 / 7 and 120 would sit inside the band.
    _set_anomaly(user_alert_monitor, metric_type="token_usage")
    builder = build_monitor_ch_builder(user_alert_monitor)
    rows = _hourly_history(dict.fromkeys((4, 6, 8, 10), 100.0)).data + [
        {"timestamp": datetime(2026, 1, 10, hour, 0), "value": None}
        for hour in (5, 7, 9)
    ]
    with (
        mock.patch.object(
            monitor_mod, "build_monitor_ch_builder", return_value=builder
        ),
        mock.patch.object(
            builder,
            "build_time_series_query",
            wraps=builder.build_time_series_query,
        ) as series,
        mock.patch.object(monitor_mod, "_send_webhook_notification") as webhook,
        _patch_ch([_ch_result([{"value": 120.0}]), _ch_result(rows)]),
    ):
        _process_monitor(user_alert_monitor, ANOMALY_NOW)
    assert series.call_args.kwargs == {"null_on_no_spend": True}
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert "(85.00 to 115.00; mean 100.00 over the last 4 periods)" in log.message
    assert webhook.call_args.args[4] == pytest.approx(115.0)


def test_anomaly_value_inside_the_band_is_normal(user_alert_monitor) -> None:
    _set_anomaly(user_alert_monitor)
    _run_anomaly(user_alert_monitor, 12.0, _hourly_history(STEADY_TEN))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "normal"
    assert user_alert_monitor.last_evaluation_at == ANOMALY_NOW


def test_anomaly_with_two_periods_is_insufficient_history(user_alert_monitor) -> None:
    _set_anomaly(user_alert_monitor)
    _run_anomaly(user_alert_monitor, 20.0, _hourly_history({9: 10.0, 10: 10.0}))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "insufficient_history"


def test_anomaly_without_a_value_records_no_data(user_alert_monitor) -> None:
    _set_anomaly(user_alert_monitor, last_evaluation_state="anomaly")
    _run_anomaly(user_alert_monitor, None, None)
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == ""
    assert user_alert_monitor.last_evaluation_at == ANOMALY_NOW


def test_static_monitor_without_a_value_records_nothing(user_alert_monitor) -> None:
    _run_anomaly(user_alert_monitor, None, None)
    assert user_alert_monitor.last_evaluation_state == ""
    assert user_alert_monitor.last_evaluation_at is None


def test_anomaly_count_counts_quiet_periods_as_zero(user_alert_monitor) -> None:
    # Rows only at 04, 06 and 08. Skipping the gaps would give [10, 10, 10]
    # (band 7..13) and fire on 0; with them as 0 the mean is 30 / 7 and the
    # lower edge is below 0.
    _set_anomaly(user_alert_monitor, operator="less_than")
    _run_anomaly(user_alert_monitor, 0.0, _hourly_history({4: 10.0, 6: 10.0, 8: 10.0}))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "normal"


@pytest.mark.parametrize(
    "metric_type,alert_frequency,start,end,period_seconds",
    [
        pytest.param(
            MonitorMetricTypeChoices.COUNT_OF_ERRORS,
            15,
            datetime(2026, 1, 10, 10, 30, tzinfo=UTC),
            datetime(2026, 1, 10, 12, 15, tzinfo=UTC),
            15 * 60,
            id="every-15-minutes",
        ),
        pytest.param(
            MonitorMetricTypeChoices.DAILY_COST,
            60,
            datetime(2026, 1, 2, tzinfo=UTC),
            datetime(2026, 1, 9, tzinfo=UTC),
            86400,
            id="daily-cost",
        ),
    ],
)
def test_anomaly_history_statement_reads_aligned_periods_with_limits(
    user_alert_monitor,
    metric_type: str,
    alert_frequency: int,
    start: datetime,
    end: datetime,
    period_seconds: int,
) -> None:
    _set_anomaly(
        user_alert_monitor, metric_type=metric_type, alert_frequency=alert_frequency
    )
    builder = build_monitor_ch_builder(user_alert_monitor)
    patcher = _patch_ch([_ch_result([{"value": 5.0}]), _ch_result([])])
    with (
        mock.patch.object(
            monitor_mod, "build_monitor_ch_builder", return_value=builder
        ),
        mock.patch.object(
            builder,
            "build_time_series_query",
            wraps=builder.build_time_series_query,
        ) as series,
        patcher,
    ):
        _process_monitor(user_alert_monitor, ANOMALY_NOW)
    series.assert_called_once_with(
        metric_type, start, end, period_seconds, null_on_no_spend=True
    )
    calls = patcher.ch_instance.execute_ch_query.call_args_list
    assert len(calls) == 2
    history_call = calls[1]
    assert history_call.kwargs["timeout_ms"] == MONITOR_QUERY_TIMEOUT_MS
    assert history_call.kwargs["server_execution_cap_ms"] == MONITOR_QUERY_TIMEOUT_MS
    assert history_call.kwargs["settings"] == MONITOR_CH_SETTINGS


def test_anomaly_out_of_range_settings_use_the_defaults(user_alert_monitor) -> None:
    # k 0 and 1 period fall back to 3 and 7: seven periods form a band, and its
    # upper edge is 10 + 3 * 1 = 13.
    _set_anomaly(
        user_alert_monitor, anomaly_std_multiplier=0.0, anomaly_history_periods=1
    )
    webhook = _run_anomaly(user_alert_monitor, 13.5, _hourly_history(STEADY_TEN))
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert webhook.call_args.args[4] == pytest.approx(13.0)


def test_muted_anomaly_monitor_creates_no_alert(user_alert_monitor) -> None:
    _set_anomaly(user_alert_monitor, is_mute=True)
    webhook = _run_anomaly(user_alert_monitor, 20.0, _hourly_history(STEADY_TEN))
    assert UserAlertMonitorLog.objects.count() == 0
    webhook.assert_not_called()
    assert user_alert_monitor.last_evaluation_state == "anomaly"


@pytest.mark.parametrize("asked,periods", [(7, 7), (90, 30)])
def test_monthly_anomaly_reaches_a_verdict_from_daily_totals(
    user_alert_monitor, asked: int, periods: int
) -> None:
    # Checked at ANOMALY_NOW, the 30-day window starts 2025-12-11 12:30, so the
    # daily buckets end at 2025-12-11 00:00. A steady 100 a day predicts a
    # 30-day total of 3000 with std 0: band 3000 +/- 3 * 5% = 2550..3450.
    monthly = MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT
    _set_anomaly(user_alert_monitor, metric_type=monthly, anomaly_history_periods=asked)
    end = datetime(2025, 12, 11, tzinfo=UTC)
    days = periods + 29
    start = end - timedelta(days=days)
    # Every day read is within the 90 days spans are kept.
    assert start >= ANOMALY_NOW - timedelta(days=90)
    rows = [
        {"timestamp": (start + timedelta(days=day)).replace(tzinfo=None), "value": 100}
        for day in range(days)
    ]
    builder = build_monitor_ch_builder(user_alert_monitor)
    with (
        mock.patch.object(
            monitor_mod, "build_monitor_ch_builder", return_value=builder
        ),
        mock.patch.object(
            builder,
            "build_time_series_query",
            wraps=builder.build_time_series_query,
        ) as series,
        mock.patch.object(monitor_mod, "_send_webhook_notification"),
        _patch_ch([_ch_result([{"value": 4000.0}]), _ch_result(rows)]),
    ):
        _process_monitor(user_alert_monitor, ANOMALY_NOW)
    series.assert_called_once_with(monthly, start, end, 86400, null_on_no_spend=True)
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert (
        f"(2550.00 to 3450.00; mean 3000.00 over the last {days} days)" in log.message
    )
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.last_evaluation_state == "anomaly"


def test_monthly_anomaly_stationary_noisy_spend_is_normal(user_alert_monitor) -> None:
    # 36 days alternating 80 and 120 (mean 100, sample std 20.28). Every
    # overlapping 30-day total is exactly 3000, which would give the 5% floor
    # band 2850..3150 and flag 3300. Summed as 30 independent days the band is
    # 3000 +/- 3 * 20.28 * sqrt(30 + 900 / 36) = 2548.72..3451.28.
    monthly = MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT
    _set_anomaly(user_alert_monitor, metric_type=monthly, anomaly_history_periods=7)
    end = datetime(2025, 12, 11, tzinfo=UTC)
    start = end - timedelta(days=36)
    rows = [
        {
            "timestamp": (start + timedelta(days=day)).replace(tzinfo=None),
            "value": 80 if day % 2 else 120,
        }
        for day in range(36)
    ]
    _run_anomaly(user_alert_monitor, 3300.0, _ch_result(rows))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "normal"


def _monthly_daily_rows(days_without_rows: range = range(0)) -> SimpleNamespace:
    """36 days of 100 before the 30-day window checked at ANOMALY_NOW; days
    in ``days_without_rows`` have no row (no spans)."""
    end = datetime(2025, 12, 11, tzinfo=UTC)
    start = end - timedelta(days=36)
    return _ch_result(
        [
            {
                "timestamp": (start + timedelta(days=day)).replace(tzinfo=None),
                "value": 100,
            }
            for day in range(36)
            if day not in days_without_rows
        ]
    )


def test_monthly_anomaly_counts_days_without_spans_as_zero(user_alert_monitor) -> None:
    # Days 10-14 have no row. As zeros: 31 x 100 and 5 x 0 (mean 86.11, sample
    # std 35.07), band 2583.33 +/- 3 * 35.07 * sqrt(30 + 900 / 36) =
    # 1802.99..3363.67, so 3400 fires. Skipped, the 31 days of 100 would give
    # 2550..3450 and 3400 would be normal.
    monthly = MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT
    _set_anomaly(user_alert_monitor, metric_type=monthly, anomaly_history_periods=7)
    _run_anomaly(user_alert_monitor, 3400.0, _monthly_daily_rows(range(10, 15)))
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert "(1802.99 to 3363.67; mean 2583.33 over the last 36 days)" in log.message
    assert user_alert_monitor.last_evaluation_state == "anomaly"


def test_monthly_spend_that_stops_fires_a_drop_monitor(user_alert_monitor) -> None:
    # No spend in the 30-day window is judged as 0 against 100 a day: band
    # 3000 +/- 3 * 5% = 2550..3450, so it fires on the lower edge.
    monthly = MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT
    _set_anomaly(
        user_alert_monitor,
        operator="less_than",
        metric_type=monthly,
        anomaly_history_periods=7,
    )
    webhook = _run_anomaly(user_alert_monitor, None, _monthly_daily_rows())
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "critical"
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert webhook.call_args.args[3] == 0.0
    assert webhook.call_args.args[4] == pytest.approx(2550.0)


def test_spend_that_stops_fires_a_drop_monitor(user_alert_monitor) -> None:
    # No spend in the window (the value query is NULL) is judged as 0 against a
    # steady 100: band 100 +/- 3 * 5% = 85..115.
    _set_anomaly(user_alert_monitor, operator="less_than", metric_type="token_usage")
    history = _hourly_history(dict.fromkeys(range(4, 11), 100.0))
    webhook = _run_anomaly(user_alert_monitor, None, history)
    log = UserAlertMonitorLog.objects.get(alert=user_alert_monitor)
    assert log.type == "critical"
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert webhook.call_args.args[3] == 0.0
    assert webhook.call_args.args[4] == pytest.approx(85.0)


def test_spend_that_stops_without_a_baseline_records_no_data(
    user_alert_monitor,
) -> None:
    _set_anomaly(user_alert_monitor, operator="less_than", metric_type="token_usage")
    _run_anomaly(user_alert_monitor, None, _hourly_history({9: 100.0, 10: 100.0}))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == ""
    assert user_alert_monitor.last_evaluation_at == ANOMALY_NOW


@pytest.mark.parametrize("current", [None, 1.0, 0.0])
def test_spend_drop_after_intermittent_spend_uses_one_baseline(
    user_alert_monitor, current: float | None
) -> None:
    # Spend at 04, 06, 08 and 10, none at 05, 07 and 09 (NULL buckets). A drop
    # monitor counts the quiet hours as 0 (mean 400 / 7, lower edge below 0)
    # whether the window had no spend, a little or a zero value: same verdict.
    _set_anomaly(user_alert_monitor, operator="less_than", metric_type="token_usage")
    rows = _hourly_history(dict.fromkeys((4, 6, 8, 10), 100.0)).data + [
        {"timestamp": datetime(2026, 1, 10, hour, 0), "value": None}
        for hour in (5, 7, 9)
    ]
    rows.sort(key=lambda row: row["timestamp"])
    _run_anomaly(user_alert_monitor, current, _ch_result(rows))
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "normal"


@pytest.mark.parametrize("current", [None, 1.0, 0.0])
def test_spend_drop_counts_hours_without_spans_as_zero(
    user_alert_monitor, current: float | None
) -> None:
    # Spend at 04, 06, 08 and 10; 05, 07 and 09 had no spans, so ClickHouse
    # returns no row for them. A drop monitor fills them with 0 (mean 400 / 7),
    # as for NULL buckets; read as [100] * 4 the band would be 85..115 and
    # every quiet window would fire.
    _set_anomaly(user_alert_monitor, operator="less_than", metric_type="token_usage")
    history = _hourly_history(dict.fromkeys((4, 6, 8, 10), 100.0))
    _run_anomaly(user_alert_monitor, current, history)
    assert UserAlertMonitorLog.objects.count() == 0
    assert user_alert_monitor.last_evaluation_state == "normal"


def test_threshold_check_without_a_builder_builds_one_for_anomaly(
    user_alert_monitor,
) -> None:
    # Callers that pass only (monitor, value, start, now) still get a verdict.
    _set_anomaly(user_alert_monitor)
    with (
        mock.patch.object(monitor_mod, "_send_webhook_notification"),
        _patch_ch([_hourly_history(STEADY_TEN)]),
    ):
        monitor_mod._check_thresholds_and_alert(
            user_alert_monitor, 20.0, ANOMALY_NOW - timedelta(hours=1), ANOMALY_NOW
        )
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.last_evaluation_state == "anomaly"
    assert UserAlertMonitorLog.objects.filter(alert=user_alert_monitor).count() == 1


def test_anomaly_history_is_read_once_until_the_monitor_changes(
    user_alert_monitor,
) -> None:
    _set_anomaly(user_alert_monitor, metric_type=MonitorMetricTypeChoices.DAILY_COST)
    _run_anomaly(user_alert_monitor, 5.0, _ch_result([]))
    # A later check in the same period reuses the closed days: one statement.
    _run_anomaly(user_alert_monitor, 5.0, None)
    assert user_alert_monitor.last_evaluation_state == "insufficient_history"
    # An edit to the monitor reads the history again.
    user_alert_monitor.save()
    _run_anomaly(user_alert_monitor, 5.0, _ch_result([]))
