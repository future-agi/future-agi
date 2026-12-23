"""Unit tests for PagerDuty and Dynatrace monitor alert delivery and trigger guards."""

import uuid
from contextlib import nullcontext
from datetime import UTC, datetime
from unittest.mock import MagicMock, patch

import pytest

from tracer.utils.monitor import (
    _handle_alert_trigger,
    _send_dynatrace_notification,
    _send_pagerduty_notification,
)


def _make_monitor(
    *,
    pagerduty_routing_key=None,
    dynatrace_environment_url=None,
    dynatrace_api_token=None,
):
    monitor = MagicMock()
    monitor.id = uuid.uuid4()
    monitor.pk = monitor.id
    monitor.name = "Latency Alert"
    monitor.metric = "p99_latency"
    monitor.metric_type = "latency"
    monitor.pagerduty_routing_key = pagerduty_routing_key
    monitor.dynatrace_environment_url = dynatrace_environment_url
    monitor.dynatrace_api_token = dynatrace_api_token
    return monitor


@pytest.mark.unit
class TestSendPagerDutyNotification:
    def test_skips_when_routing_key_unset(self):
        monitor = _make_monitor(pagerduty_routing_key=None)
        with patch("tracer.utils.monitor.post_webhook") as mock_post:
            _send_pagerduty_notification(monitor, "breached", "critical")
            mock_post.assert_not_called()

    def test_sends_events_v2_payload(self):
        monitor = _make_monitor(pagerduty_routing_key="pd-routing-secret")
        with patch("tracer.utils.monitor.post_webhook") as mock_post:
            _send_pagerduty_notification(monitor, "p99 > 2s", "critical")

        mock_post.assert_called_once()
        url = mock_post.call_args.args[0]
        payload = mock_post.call_args.kwargs["json"]
        headers = mock_post.call_args.kwargs["headers"]

        assert url == "https://events.pagerduty.com/v2/enqueue"
        assert headers["Content-Type"] == "application/json"
        assert payload["routing_key"] == "pd-routing-secret"
        assert payload["event_action"] == "trigger"
        assert payload["dedup_key"] == f"futureagi-observe:{monitor.id}:critical"
        assert payload["payload"]["severity"] == "critical"
        assert payload["payload"]["summary"] == "p99 > 2s"
        assert payload["payload"]["source"] == "futureagi-observe"
        assert payload["payload"]["custom_details"]["monitor_id"] == str(monitor.id)
        assert mock_post.call_args.kwargs["timeout"] == 10

    def test_failure_log_never_leaks_routing_key_or_message(self):
        monitor = _make_monitor(pagerduty_routing_key="pd-super-secret-key")
        with (
            patch(
                "tracer.utils.monitor.post_webhook",
                side_effect=RuntimeError("pd-super-secret-key failed"),
            ),
            patch("tracer.utils.monitor.logger") as mock_logger,
        ):
            _send_pagerduty_notification(monitor, "private-alert-body", "warning")

        mock_logger.error.assert_called_once_with(
            "monitor_pagerduty_failed", monitor_id=str(monitor.id)
        )
        assert "pd-super-secret-key" not in str(mock_logger.mock_calls)
        assert "private-alert-body" not in str(mock_logger.mock_calls)


@pytest.mark.unit
class TestSendDynatraceNotification:
    def test_skips_unless_both_url_and_token_configured(self):
        for env_url, token in (
            (None, "dt-token"),
            ("", "dt-token"),
            ("https://abc12345.live.dynatrace.com", None),
            ("https://abc12345.live.dynatrace.com", ""),
        ):
            monitor = _make_monitor(
                dynatrace_environment_url=env_url,
                dynatrace_api_token=token,
            )
            with patch("tracer.utils.monitor.post_webhook") as mock_post:
                _send_dynatrace_notification(monitor, "breached", "critical")
                mock_post.assert_not_called()

    def test_sends_events_v2_ingest_payload(self):
        monitor = _make_monitor(
            dynatrace_environment_url="https://abc12345.live.dynatrace.com/",
            dynatrace_api_token="dt0c01.PUB.SECRET",
        )
        with patch("tracer.utils.monitor.post_webhook") as mock_post:
            _send_dynatrace_notification(
                monitor,
                "error rate breached",
                "critical",
                current_value=0.42,
                threshold_value=0.25,
            )

        mock_post.assert_called_once()
        url = mock_post.call_args.args[0]
        payload = mock_post.call_args.kwargs["json"]
        headers = mock_post.call_args.kwargs["headers"]

        assert url == "https://abc12345.live.dynatrace.com/api/v2/events/ingest"
        assert headers["Authorization"] == "Api-Token dt0c01.PUB.SECRET"
        assert headers["Content-Type"] == "application/json"
        assert payload["eventType"] == "ERROR_EVENT"
        assert payload["title"] == "[CRITICAL] Latency Alert"
        assert payload["properties"]["dt.event.description"] == "error rate breached"
        assert payload["properties"]["futureagi.monitor_id"] == str(monitor.id)
        assert payload["properties"]["futureagi.current_value"] == "0.42"
        assert payload["properties"]["futureagi.threshold_value"] == "0.25"
        assert mock_post.call_args.kwargs["timeout"] == 10

    def test_warning_uses_custom_alert_event_type(self):
        monitor = _make_monitor(
            dynatrace_environment_url="https://abc12345.live.dynatrace.com",
            dynatrace_api_token="dt0c01.PUB.SECRET",
        )
        with patch("tracer.utils.monitor.post_webhook") as mock_post:
            _send_dynatrace_notification(monitor, "warn msg", "warning")

        assert mock_post.call_args.kwargs["json"]["eventType"] == "CUSTOM_ALERT"

    def test_failure_log_never_leaks_token_url_or_message(self):
        monitor = _make_monitor(
            dynatrace_environment_url="https://secret-env.live.dynatrace.com",
            dynatrace_api_token="dt0c01.PUB.TOPSECRET",
        )
        with (
            patch(
                "tracer.utils.monitor.post_webhook",
                side_effect=RuntimeError("dt0c01.PUB.TOPSECRET secret-env"),
            ),
            patch("tracer.utils.monitor.logger") as mock_logger,
        ):
            _send_dynatrace_notification(monitor, "private-dt-body", "critical")

        mock_logger.error.assert_called_once_with(
            "monitor_dynatrace_failed", monitor_id=str(monitor.id)
        )
        assert "TOPSECRET" not in str(mock_logger.mock_calls)
        assert "secret-env" not in str(mock_logger.mock_calls)
        assert "private-dt-body" not in str(mock_logger.mock_calls)


@pytest.mark.unit
class TestHandleAlertTriggerGuardsAndChannels:
    def test_skips_when_muted_under_lock(self):
        monitor = _make_monitor(
            pagerduty_routing_key="pd-key",
            dynatrace_environment_url="https://env.live.dynatrace.com",
            dynatrace_api_token="dt-token",
        )
        locked_qs = MagicMock()
        locked_qs.filter.return_value.values_list.return_value.first.return_value = None

        with (
            patch(
                "tracer.utils.monitor.transaction.atomic", return_value=nullcontext()
            ),
            patch("tracer.utils.monitor.UserAlertMonitor") as mock_monitor_cls,
            patch("tracer.utils.monitor.UserAlertMonitorLog") as mock_log_cls,
            patch("tracer.utils.monitor._send_alert_email") as mock_email,
            patch("tracer.utils.monitor._send_pagerduty_notification") as mock_pd,
            patch("tracer.utils.monitor._send_dynatrace_notification") as mock_dt,
        ):
            mock_monitor_cls.objects.select_for_update.return_value = locked_qs
            _handle_alert_trigger(monitor, "msg", "critical")

        mock_log_cls.objects.create.assert_not_called()
        mock_email.assert_not_called()
        mock_pd.assert_not_called()
        mock_dt.assert_not_called()

    def test_skips_duplicate_window_notification(self):
        monitor = _make_monitor(pagerduty_routing_key="pd-key")
        locked_qs = MagicMock()
        locked_qs.filter.return_value.values_list.return_value.first.return_value = (
            monitor.pk
        )
        start = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
        now = datetime(2026, 12, 22, 11, 0, tzinfo=UTC)

        with (
            patch(
                "tracer.utils.monitor.transaction.atomic", return_value=nullcontext()
            ),
            patch("tracer.utils.monitor.UserAlertMonitor") as mock_monitor_cls,
            patch("tracer.utils.monitor.UserAlertMonitorLog") as mock_log_cls,
            patch("tracer.utils.monitor._send_pagerduty_notification") as mock_pd,
            patch("tracer.utils.monitor._send_dynatrace_notification") as mock_dt,
        ):
            mock_monitor_cls.objects.select_for_update.return_value = locked_qs
            mock_log_cls.all_objects.filter.return_value.exists.return_value = True
            _handle_alert_trigger(
                monitor, "msg", "critical", time_window_start=start, now=now
            )

        mock_log_cls.objects.create.assert_not_called()
        mock_pd.assert_not_called()
        mock_dt.assert_not_called()

    def test_dispatches_pagerduty_and_dynatrace_on_trigger(self):
        monitor = _make_monitor(
            pagerduty_routing_key="pd-key",
            dynatrace_environment_url="https://env.live.dynatrace.com",
            dynatrace_api_token="dt-token",
        )
        locked_qs = MagicMock()
        locked_qs.filter.return_value.values_list.return_value.first.return_value = (
            monitor.pk
        )
        start = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
        now = datetime(2026, 12, 22, 11, 0, tzinfo=UTC)

        with (
            patch(
                "tracer.utils.monitor.transaction.atomic", return_value=nullcontext()
            ),
            patch("tracer.utils.monitor.UserAlertMonitor") as mock_monitor_cls,
            patch("tracer.utils.monitor.UserAlertMonitorLog") as mock_log_cls,
            patch("tracer.utils.monitor._send_alert_email") as mock_email,
            patch("tracer.utils.monitor._send_slack_notification") as mock_slack,
            patch("tracer.utils.monitor._send_webhook_notification") as mock_webhook,
            patch("tracer.utils.monitor._send_pagerduty_notification") as mock_pd,
            patch("tracer.utils.monitor._send_dynatrace_notification") as mock_dt,
        ):
            mock_monitor_cls.objects.select_for_update.return_value = locked_qs
            mock_log_cls.all_objects.filter.return_value.exists.return_value = False
            _handle_alert_trigger(
                monitor,
                "breach msg",
                "critical",
                time_window_start=start,
                now=now,
                current_value=0.8,
                threshold_value=0.5,
            )

        mock_log_cls.objects.create.assert_called_once()
        mock_email.assert_called_once_with(monitor, "breach msg", "critical")
        mock_slack.assert_called_once_with(monitor, "breach msg", "critical")
        mock_webhook.assert_called_once_with(
            monitor, "breach msg", "critical", 0.8, 0.5
        )
        mock_pd.assert_called_once_with(monitor, "breach msg", "critical")
        mock_dt.assert_called_once_with(monitor, "breach msg", "critical", 0.8, 0.5)
