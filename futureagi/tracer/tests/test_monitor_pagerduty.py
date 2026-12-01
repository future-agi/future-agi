"""PagerDuty delivery for metric monitors: one incident per monitor."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from django.utils import timezone
from rest_framework import status

from integrations.models import (
    ConnectionStatus,
    IntegrationConnection,
    IntegrationPlatform,
)
from integrations.services.credentials import CredentialManager
from tracer.models.monitor import UserAlertMonitor
from tracer.utils.monitor import _check_static_threshold, _handle_alert_trigger
from tracer.views.alerts import _metric_write

ROUTING_KEY = "R0UTINGKEYMONITOR000000000000000"


@pytest.fixture
def pagerduty_connection(organization, workspace, user, monkeypatch):
    monkeypatch.setattr(
        CredentialManager, "decrypt", lambda value: {"routing_key": ROUTING_KEY}
    )
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.PAGERDUTY,
        display_name="On-call",
        host_url="https://events.pagerduty.com",
        encrypted_credentials=b"test-credentials",
        external_project_name="P-ONCALL",
        # The sync job pauses a connection with no mapped project; that must
        # not stop paging.
        status=ConnectionStatus.PAUSED,
    )


@pytest.fixture
def paged_monitor(user_alert_monitor, pagerduty_connection):
    user_alert_monitor.pagerduty_connection = pagerduty_connection
    user_alert_monitor.save(update_fields=["pagerduty_connection"])
    return user_alert_monitor


@contextmanager
def _other_senders():
    with (
        patch("tracer.utils.monitor._send_alert_email") as email,
        patch("tracer.utils.monitor._send_slack_notification") as slack,
        patch("tracer.utils.monitor._send_webhook_notification") as webhook,
    ):
        yield email, slack, webhook


def _pagerduty_post(**kwargs):
    response = MagicMock(status_code=202)
    response.raise_for_status = MagicMock()
    kwargs.setdefault("return_value", response)
    return patch("integrations.services.pagerduty_service.requests.post", **kwargs)


def _check(monitor, value):
    # critical_threshold_value is 0.1 with greater_than in the fixture.
    return _check_static_threshold(monitor, value, None, timezone.now())


@pytest.mark.django_db
class TestMonitorPagerDuty:
    def test_breach_triggers_and_recovery_resolves_the_same_incident(
        self, paged_monitor
    ):
        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.9)
            _check(paged_monitor, 0.95)
            paged_monitor.refresh_from_db()
            assert paged_monitor.pagerduty_incident_open is True
            _check(paged_monitor, 0.05)
            _check(paged_monitor, 0.01)

        events = [call.kwargs["json"] for call in post.call_args_list]
        assert [event["event_action"] for event in events] == [
            "trigger",
            "trigger",
            "resolve",
        ]
        assert {event["dedup_key"] for event in events} == {
            f"futureagi-monitor:{paged_monitor.id}"
        }
        assert events[0]["payload"]["severity"] == "critical"
        assert events[0]["payload"]["source"] == "futureagi-monitors"
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is False

    def test_two_monitors_with_the_same_metric_type_open_two_incidents(
        self, paged_monitor, pagerduty_connection
    ):
        second = UserAlertMonitor.objects.create(
            organization=paged_monitor.organization,
            workspace=paged_monitor.workspace,
            project=paged_monitor.project,
            name="Second alert",
            metric_type=paged_monitor.metric_type,
            threshold_operator="greater_than",
            threshold_type="static",
            critical_threshold_value=0.1,
            pagerduty_connection=pagerduty_connection,
        )

        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.9)
            _check(second, 0.9)

        keys = [call.kwargs["json"]["dedup_key"] for call in post.call_args_list]
        assert keys == [
            f"futureagi-monitor:{paged_monitor.id}",
            f"futureagi-monitor:{second.id}",
        ]

    def test_healthy_check_without_an_open_incident_sends_nothing(self, paged_monitor):
        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.05)
        post.assert_not_called()

    def test_monitor_without_a_connection_never_calls_pagerduty(
        self, user_alert_monitor
    ):
        with _other_senders(), _pagerduty_post() as post:
            _check(user_alert_monitor, 0.9)
            _check(user_alert_monitor, 0.05)
        post.assert_not_called()

    def test_pagerduty_failure_is_logged_without_credentials_and_does_not_block(
        self, paged_monitor
    ):
        error = requests.HTTPError(f"400 Client Error for key {ROUTING_KEY}")
        with (
            _other_senders() as (email, slack, webhook),
            _pagerduty_post(side_effect=error),
            patch("tracer.utils.monitor.logger") as logger,
        ):
            _handle_alert_trigger(paged_monitor, "Errors breached", "critical")

        email.assert_called_once()
        slack.assert_called_once()
        webhook.assert_called_once()
        logger.error.assert_called_once_with(
            "monitor_pagerduty_failed",
            monitor_id=str(paged_monitor.id),
            action="trigger",
            error_type="HTTPError",
        )
        assert ROUTING_KEY not in str(logger.mock_calls)
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is False

    def test_failed_resolve_keeps_the_incident_open_for_the_next_check(
        self, paged_monitor
    ):
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_incident_open=True
        )
        paged_monitor.refresh_from_db()
        with (
            _other_senders(),
            _pagerduty_post(side_effect=requests.ConnectionError(ROUTING_KEY)),
        ):
            _check(paged_monitor, 0.05)
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is True

        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.05)
        assert post.call_args.kwargs["json"]["event_action"] == "resolve"
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is False

    def test_monitor_without_a_workspace_never_pages(self, paged_monitor):
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(workspace=None)
        paged_monitor.refresh_from_db()

        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.9)

        post.assert_not_called()

    def test_editing_a_metric_alert_keeps_an_incident_opened_meanwhile(
        self, paged_monitor, organization, workspace, user
    ):
        stale = UserAlertMonitor.objects.get(pk=paged_monitor.pk)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_incident_open=True
        )
        request = SimpleNamespace(validated_data={"name": "Renamed alert"}, user=user)

        _metric_write(request, organization, workspace, stale)

        paged_monitor.refresh_from_db()
        assert paged_monitor.name == "Renamed alert"
        assert paged_monitor.pagerduty_incident_open is True


@pytest.mark.api
@pytest.mark.django_db
class TestMonitorPagerDutyConnectionScope:
    def _create(self, auth_client, observe_project, connection):
        return auth_client.post(
            "/tracer/alerts/",
            {
                "kind": "metric",
                "name": "Latency page",
                "project": str(observe_project.id),
                "metric_type": "span_response_time",
                "threshold_type": "static",
                "threshold_operator": "greater_than",
                "critical_threshold_value": 1,
                "pagerduty_connection": str(connection.id),
            },
            format="json",
        )

    def test_metric_alert_stores_a_workspace_pagerduty_connection(
        self, monkeypatch, auth_client, observe_project, pagerduty_connection
    ):
        monkeypatch.setattr(
            "tracer.views.alerts.check_ee_can_create", lambda *args, **kwargs: None
        )
        created = self._create(auth_client, observe_project, pagerduty_connection)

        assert created.status_code == status.HTTP_201_CREATED, created.json()
        monitor = UserAlertMonitor.no_workspace_objects.get(
            pk=created.json()["result"]["id"]
        )
        assert monitor.pagerduty_connection_id == pagerduty_connection.id
        assert monitor.pagerduty_incident_open is False

    def test_metric_alert_rejects_a_connection_from_another_workspace(
        self, monkeypatch, auth_client, organization, user, observe_project
    ):
        from accounts.models.workspace import Workspace

        monkeypatch.setattr(
            "tracer.views.alerts.check_ee_can_create", lambda *args, **kwargs: None
        )
        other_workspace = Workspace.objects.create(
            name="Other on-call",
            organization=organization,
            created_by=user,
            is_active=True,
        )
        foreign = IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            created_by=user,
            platform=IntegrationPlatform.PAGERDUTY,
            display_name="Other on-call",
            host_url="https://events.pagerduty.com",
            encrypted_credentials=b"test-credentials",
            external_project_name="P-OTHER",
        )

        created = self._create(auth_client, observe_project, foreign)

        assert created.status_code == status.HTTP_400_BAD_REQUEST
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name="Latency page"
        ).exists()
