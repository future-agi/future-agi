"""Alert reads show whether a webhook is set, never the saved URLs."""

import pytest

from tracer.models.monitor import UserAlertMonitor
from tracer.serializers.monitor import (
    UserAlertMonitorDetailSerializer,
    UserAlertMonitorSerializer,
)

HOOK = "https://hooks.example.com/services/synthetic-token"
SLACK_HOOK = "https://hooks.slack.example.com/services/synthetic-token"


def _monitor(**overrides):
    return UserAlertMonitor(
        name="Synthetic alert",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=1,
        alert_frequency=60,
        **overrides,
    )


@pytest.mark.parametrize(
    "serializer_class", [UserAlertMonitorSerializer, UserAlertMonitorDetailSerializer]
)
def test_read_omits_urls_and_reports_configured_state(serializer_class):
    monitor = _monitor(webhook_url=HOOK, slack_webhook_url=SLACK_HOOK)

    data = serializer_class(monitor).data

    assert "webhook_url" not in data
    assert "slack_webhook_url" not in data
    assert HOOK not in str(dict(data))
    assert SLACK_HOOK not in str(dict(data))
    assert data["webhook_configured"] is True
    assert data["slack_webhook_configured"] is True


@pytest.mark.parametrize(
    "serializer_class", [UserAlertMonitorSerializer, UserAlertMonitorDetailSerializer]
)
def test_read_reports_unset_webhooks_as_not_configured(serializer_class):
    data = serializer_class(_monitor()).data

    assert data["webhook_configured"] is False
    assert data["slack_webhook_configured"] is False
