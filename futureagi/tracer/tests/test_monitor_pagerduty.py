"""PagerDuty delivery for metric monitors: one incident per monitor."""

import uuid
from contextlib import contextmanager
from datetime import timedelta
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
from tracer.utils import monitor as monitor_utils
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
            assert (
                paged_monitor.pagerduty_incident_connection_id
                == paged_monitor.pagerduty_connection_id
            )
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
        assert paged_monitor.pagerduty_incident_connection_id is None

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
            pagerduty_incident_open=True,
            pagerduty_incident_connection=paged_monitor.pagerduty_connection,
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
            pagerduty_incident_open=True,
            pagerduty_incident_connection=paged_monitor.pagerduty_connection,
        )
        request = SimpleNamespace(validated_data={"name": "Renamed alert"}, user=user)

        _metric_write(request, organization, workspace, stale)

        paged_monitor.refresh_from_db()
        assert paged_monitor.name == "Renamed alert"
        assert paged_monitor.pagerduty_incident_open is True
        assert (
            paged_monitor.pagerduty_incident_connection_id
            == paged_monitor.pagerduty_connection_id
        )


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

    def _foreign_connection(self, organization, user):
        from accounts.models.workspace import Workspace

        other_workspace = Workspace.objects.create(
            name="Other on-call",
            organization=organization,
            created_by=user,
            is_active=True,
        )
        return IntegrationConnection.no_workspace_objects.create(
            organization=organization,
            workspace=other_workspace,
            created_by=user,
            platform=IntegrationPlatform.PAGERDUTY,
            display_name="Other on-call",
            host_url="https://events.pagerduty.com",
            encrypted_credentials=b"test-credentials",
            external_project_name="P-OTHER",
        )

    def test_a_foreign_connection_reads_like_a_missing_one_on_alerts(
        self, monkeypatch, auth_client, organization, user, observe_project
    ):
        monkeypatch.setattr(
            "tracer.views.alerts.check_ee_can_create", lambda *args, **kwargs: None
        )
        foreign = self._foreign_connection(organization, user)
        missing = SimpleNamespace(id=uuid.uuid4())

        foreign_response = self._create(auth_client, observe_project, foreign)
        missing_response = self._create(auth_client, observe_project, missing)

        assert foreign_response.status_code == status.HTTP_400_BAD_REQUEST
        assert missing_response.status_code == status.HTTP_400_BAD_REQUEST
        assert foreign_response.json() == missing_response.json()
        assert "not available in this workspace" in str(foreign_response.json())

    def test_a_foreign_connection_reads_like_a_missing_one_on_monitors(
        self,
        monkeypatch,
        auth_client,
        organization,
        user,
        observe_project,
        user_alert_monitor,
    ):
        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_can_create", lambda *args, **kwargs: None
        )
        foreign = self._foreign_connection(organization, user)

        def create(connection_id):
            return auth_client.post(
                "/tracer/user-alerts/",
                {
                    "name": "Latency page",
                    "project": str(observe_project.id),
                    "metric_type": "span_response_time",
                    "threshold_type": "static",
                    "threshold_operator": "greater_than",
                    "critical_threshold_value": 1,
                    "pagerduty_connection": str(connection_id),
                },
                format="json",
            )

        def edit(connection_id):
            return auth_client.patch(
                f"/tracer/user-alerts/{user_alert_monitor.id}/",
                {"pagerduty_connection": str(connection_id)},
                format="json",
            )

        for send in (create, edit):
            foreign_response = send(foreign.id)
            missing_response = send(uuid.uuid4())
            assert foreign_response.status_code == status.HTTP_400_BAD_REQUEST
            assert foreign_response.json() == missing_response.json()

        error = create(foreign.id).json()
        assert "not available in this workspace" in str(error)
        user_alert_monitor.refresh_from_db()
        assert user_alert_monitor.pagerduty_connection_id is None


KEY_A = "KEY-test-credentials"
KEY_B = "KEY-other-credentials"


@pytest.fixture
def keyed_routing(monkeypatch, pagerduty_connection):
    """Each connection's routing key follows its stored credentials."""
    monkeypatch.setattr(
        CredentialManager,
        "decrypt",
        lambda value: {"routing_key": "KEY-" + bytes(value).decode()},
    )


@pytest.fixture
def other_connection(organization, workspace, user):
    return IntegrationConnection.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        created_by=user,
        platform=IntegrationPlatform.PAGERDUTY,
        display_name="Secondary on-call",
        host_url="https://events.pagerduty.com",
        encrypted_credentials=b"other-credentials",
        external_project_name="P-SECONDARY",
        status=ConnectionStatus.ACTIVE,
    )


@pytest.fixture
def dispatched(monkeypatch):
    """Monitor ids handed to the stranded-incident activity after commit."""
    calls = []
    monkeypatch.setattr(
        monitor_utils.resolve_stranded_monitor_incidents,
        "delay",
        lambda *args: calls.append(list(args[0]) if args else None),
    )
    return calls


def _open_incident(monitor):
    with _other_senders(), _pagerduty_post():
        _check(monitor, 0.9)
    monitor.refresh_from_db()
    assert monitor.pagerduty_incident_open is True


def _sent(post):
    return [
        (call.kwargs["json"]["event_action"], call.kwargs["json"]["routing_key"])
        for call in post.call_args_list
    ]


def _assert_closed(monitor):
    stored = UserAlertMonitor._base_manager.get(pk=monitor.pk)
    assert stored.pagerduty_incident_open is False
    assert stored.pagerduty_incident_connection_id is None


@pytest.mark.django_db
class TestMonitorIncidentFollowsItsConnection:
    def test_trigger_records_the_connection_it_opened_on(
        self, keyed_routing, paged_monitor, pagerduty_connection
    ):
        _open_incident(paged_monitor)
        assert paged_monitor.pagerduty_incident_connection_id == (
            pagerduty_connection.id
        )

    def test_clearing_the_connection_resolves_on_the_original_one(
        self,
        keyed_routing,
        paged_monitor,
        organization,
        workspace,
        user,
        dispatched,
        django_capture_on_commit_callbacks,
    ):
        _open_incident(paged_monitor)
        request = SimpleNamespace(
            validated_data={"pagerduty_connection": None}, user=user
        )
        with django_capture_on_commit_callbacks(execute=True):
            _metric_write(request, organization, workspace, paged_monitor)

        assert dispatched == [[str(paged_monitor.id)]]
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents(dispatched[0]) == 1
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    def test_a_healthy_check_after_the_connection_was_cleared_still_resolves(
        self, keyed_routing, paged_monitor
    ):
        _open_incident(paged_monitor)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_connection=None
        )
        paged_monitor.refresh_from_db()

        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.05)

        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    def test_changing_the_connection_resolves_the_old_incident_on_the_old_key(
        self,
        keyed_routing,
        paged_monitor,
        other_connection,
        organization,
        workspace,
        user,
        dispatched,
        django_capture_on_commit_callbacks,
    ):
        _open_incident(paged_monitor)
        request = SimpleNamespace(
            validated_data={"pagerduty_connection": str(other_connection.id)},
            user=user,
        )
        with django_capture_on_commit_callbacks(execute=True):
            _metric_write(request, organization, workspace, paged_monitor)

        assert dispatched == [[str(paged_monitor.id)]]
        with _pagerduty_post() as post:
            monitor_utils.resolve_stranded_incidents(dispatched[0])
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

        paged_monitor.refresh_from_db()
        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.9)
        assert _sent(post) == [("trigger", KEY_B)]
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_connection_id == other_connection.id

    def test_a_breach_on_a_new_connection_first_resolves_the_old_incident(
        self, keyed_routing, paged_monitor, other_connection
    ):
        _open_incident(paged_monitor)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_connection=other_connection
        )
        paged_monitor.refresh_from_db()

        with _other_senders(), _pagerduty_post() as post:
            _check(paged_monitor, 0.9)

        assert _sent(post) == [("resolve", KEY_A), ("trigger", KEY_B)]
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is True
        assert paged_monitor.pagerduty_incident_connection_id == other_connection.id

    def test_muting_resolves_the_open_incident(
        self,
        keyed_routing,
        paged_monitor,
        organization,
        workspace,
        user,
        dispatched,
        django_capture_on_commit_callbacks,
    ):
        _open_incident(paged_monitor)
        request = SimpleNamespace(validated_data={"enabled": False}, user=user)
        with django_capture_on_commit_callbacks(execute=True):
            _metric_write(request, organization, workspace, paged_monitor)

        paged_monitor.refresh_from_db()
        assert paged_monitor.is_mute is True
        assert dispatched == [[str(paged_monitor.id)]]
        with _pagerduty_post() as post:
            monitor_utils.resolve_stranded_incidents(dispatched[0])
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    def test_a_deleted_monitor_is_swept_by_the_alert_check(
        self, keyed_routing, paged_monitor, monkeypatch
    ):
        _open_incident(paged_monitor)
        # Deleted without a view (as project deletion does): nothing dispatched.
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(deleted=True)
        sweep = MagicMock()
        monkeypatch.setattr(
            monitor_utils.resolve_stranded_monitor_incidents, "delay", sweep
        )
        monkeypatch.setattr(monitor_utils.process_monitor_task, "delay", MagicMock())

        monitor_utils.check_alerts._original_func()

        sweep.assert_called_once_with()
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents() == 1
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    def test_an_unchanged_monitor_is_left_to_its_own_recovery(
        self, keyed_routing, paged_monitor
    ):
        _open_incident(paged_monitor)

        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents() == 0

        post.assert_not_called()
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_incident_open is True

    def test_a_deleted_original_connection_keeps_the_incident_marked_open(
        self, keyed_routing, paged_monitor, pagerduty_connection
    ):
        _open_incident(paged_monitor)
        IntegrationConnection.no_workspace_objects.filter(
            pk=pagerduty_connection.pk
        ).update(deleted=True)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_connection=None
        )
        paged_monitor.refresh_from_db()

        with (
            _pagerduty_post() as post,
            patch("tracer.utils.monitor.logger") as logger,
        ):
            # Not retried by the sweep, and a direct resolve reports why.
            assert monitor_utils.resolve_stranded_incidents() == 0
            assert (
                monitor_utils.resolve_monitor_pagerduty_incident(paged_monitor)
                is False
            )

        post.assert_not_called()
        logger.warning.assert_called_once_with(
            "monitor_pagerduty_unavailable",
            monitor_id=str(paged_monitor.id),
            action="resolve",
            error_code="pagerduty_connection_unavailable",
        )
        stored = UserAlertMonitor._base_manager.get(pk=paged_monitor.pk)
        assert stored.pagerduty_incident_open is True
        assert stored.pagerduty_incident_connection_id == pagerduty_connection.id


@pytest.mark.api
@pytest.mark.django_db
class TestMonitorWritesResolveStrandedIncidents:
    @pytest.mark.parametrize("write", ["destroy", "bulk_delete", "mute", "alerts"])
    def test_write_dispatches_the_resolve_after_commit(
        self,
        auth_client,
        keyed_routing,
        paged_monitor,
        dispatched,
        django_capture_on_commit_callbacks,
        write,
    ):
        _open_incident(paged_monitor)
        monitor_id = str(paged_monitor.id)
        with django_capture_on_commit_callbacks(execute=True):
            if write == "destroy":
                response = auth_client.delete(f"/tracer/user-alerts/{monitor_id}/")
            elif write == "bulk_delete":
                response = auth_client.delete(
                    "/tracer/user-alerts/", {"ids": [monitor_id]}, format="json"
                )
            elif write == "mute":
                response = auth_client.post(
                    "/tracer/user-alerts/bulk-mute/",
                    {"ids": [monitor_id], "is_mute": True},
                    format="json",
                )
            else:
                response = auth_client.delete(f"/tracer/alerts/metric/{monitor_id}/")

        assert response.status_code < 300, response.content
        assert dispatched == [[monitor_id]]
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents(dispatched[0]) == 1
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    @pytest.mark.parametrize("surface", ["user_alerts", "alerts"])
    def test_deleting_keeps_an_incident_opened_after_the_monitor_was_read(
        self,
        auth_client,
        keyed_routing,
        paged_monitor,
        dispatched,
        django_capture_on_commit_callbacks,
        monkeypatch,
        surface,
    ):
        from tracer.views.alerts import AlertDetailView
        from tracer.views.monitor import UserAlertMonitorView

        # The view read the monitor before an alert check opened the incident.
        stale = UserAlertMonitor.objects.get(pk=paged_monitor.pk)
        _open_incident(paged_monitor)
        monitor_id = str(paged_monitor.id)
        if surface == "user_alerts":
            monkeypatch.setattr(UserAlertMonitorView, "get_object", lambda self: stale)
            url = f"/tracer/user-alerts/{monitor_id}/"
        else:
            monkeypatch.setattr(
                AlertDetailView, "_get_metric", lambda self, *args: stale
            )
            url = f"/tracer/alerts/metric/{monitor_id}/"

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.delete(url)

        assert response.status_code < 300, response.content
        stored = UserAlertMonitor._base_manager.get(pk=paged_monitor.pk)
        assert stored.deleted is True
        assert stored.pagerduty_incident_open is True
        assert dispatched == [[monitor_id]]

    def test_patching_the_connection_dispatches_the_old_incidents_resolve(
        self,
        auth_client,
        keyed_routing,
        paged_monitor,
        other_connection,
        dispatched,
        django_capture_on_commit_callbacks,
    ):
        _open_incident(paged_monitor)
        monitor_id = str(paged_monitor.id)

        with django_capture_on_commit_callbacks(execute=True):
            response = auth_client.patch(
                f"/tracer/user-alerts/{monitor_id}/",
                {"pagerduty_connection": str(other_connection.id)},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        paged_monitor.refresh_from_db()
        assert paged_monitor.pagerduty_connection_id == other_connection.id
        assert dispatched == [[monitor_id]]
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents(dispatched[0]) == 1
        assert _sent(post) == [("resolve", KEY_A)]
        _assert_closed(paged_monitor)

    def test_create_takes_the_workspace_from_the_request_not_the_body(
        self, auth_client, monkeypatch, organization, user, observe_project
    ):
        from accounts.models.workspace import Workspace

        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_can_create", lambda *args, **kwargs: None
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

        response = auth_client.post(
            "/tracer/user-alerts/",
            {
                "name": "Latency page",
                "project": str(observe_project.id),
                "workspace": str(other_workspace.id),
                "metric_type": "span_response_time",
                "threshold_type": "static",
                "threshold_operator": "greater_than",
                "critical_threshold_value": 1,
                "pagerduty_connection": str(foreign.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not available in this workspace" in str(response.json())
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name="Latency page"
        ).exists()


def _http_error(status_code):
    response = requests.Response()
    response.status_code = status_code
    return requests.HTTPError(str(status_code), response=response)


def _accepted_except(action, error):
    """A PagerDuty post that raises for one event action and accepts the rest."""

    def post(*args, **kwargs):
        if kwargs["json"]["event_action"] == action:
            raise error
        response = MagicMock(status_code=202)
        response.raise_for_status = MagicMock()
        return response

    return post


def _stored(monitor):
    return UserAlertMonitor._base_manager.get(pk=monitor.pk)


@pytest.mark.django_db
class TestMonitorIncidentsStayTracked:
    def test_an_old_incident_whose_resolve_failed_is_kept_until_resolved(
        self, keyed_routing, paged_monitor, pagerduty_connection, other_connection
    ):
        _open_incident(paged_monitor)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(
            pagerduty_connection=other_connection
        )
        paged_monitor.refresh_from_db()

        with (
            _other_senders(),
            _pagerduty_post(
                side_effect=_accepted_except("resolve", requests.ConnectionError())
            ) as post,
        ):
            _check(paged_monitor, 0.9)

        assert _sent(post) == [("resolve", KEY_A), ("trigger", KEY_B)]
        stored = _stored(paged_monitor)
        assert stored.pagerduty_incident_open is True
        assert stored.pagerduty_incident_connection_id == other_connection.id
        assert stored.pagerduty_stale_incident_connections == [
            pagerduty_connection.id
        ]

        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents() == 1
        assert _sent(post) == [("resolve", KEY_A)]
        stored = _stored(paged_monitor)
        assert stored.pagerduty_stale_incident_connections == []
        # The incident on the new connection is still the monitor's own.
        assert stored.pagerduty_incident_open is True
        assert stored.pagerduty_incident_connection_id == other_connection.id

    def test_a_failing_sweep_backs_off_instead_of_retrying_every_run(
        self, keyed_routing, paged_monitor
    ):
        _open_incident(paged_monitor)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(is_mute=True)

        with _pagerduty_post(side_effect=_http_error(503)):
            assert monitor_utils.resolve_stranded_incidents() == 0
        stored = _stored(paged_monitor)
        assert stored.pagerduty_resolve_attempts == 1
        assert stored.pagerduty_resolve_next_at > timezone.now()
        assert stored.pagerduty_incident_open is True

        # Still backing off: neither swept nor dispatched by the alert check.
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents() == 0
        post.assert_not_called()
        assert not monitor_utils._stranded_incidents(timezone.now()).exists()

        UserAlertMonitor._base_manager.filter(pk=paged_monitor.pk).update(
            pagerduty_resolve_next_at=timezone.now() - timedelta(seconds=1)
        )
        with _pagerduty_post() as post:
            assert monitor_utils.resolve_stranded_incidents() == 1
        assert _sent(post) == [("resolve", KEY_A)]
        stored = _stored(paged_monitor)
        assert stored.pagerduty_resolve_attempts == 0
        assert stored.pagerduty_resolve_next_at is None
        _assert_closed(paged_monitor)

    def test_a_rejected_resolve_waits_the_longest_backoff(
        self, keyed_routing, paged_monitor
    ):
        _open_incident(paged_monitor)
        UserAlertMonitor.objects.filter(pk=paged_monitor.pk).update(is_mute=True)

        with _pagerduty_post(side_effect=_http_error(400)):
            assert monitor_utils.resolve_stranded_incidents() == 0

        stored = _stored(paged_monitor)
        assert stored.pagerduty_resolve_next_at >= timezone.now() + timedelta(hours=5)
        assert stored.pagerduty_incident_open is True

    def test_a_breach_records_the_incident_even_if_the_check_saw_it_open(
        self, keyed_routing, paged_monitor, pagerduty_connection
    ):
        _open_incident(paged_monitor)
        # A sweep resolved and cleared it while this check was running.
        UserAlertMonitor._base_manager.filter(pk=paged_monitor.pk).update(
            pagerduty_incident_open=False, pagerduty_incident_connection=None
        )

        with _other_senders(), _pagerduty_post():
            _check(paged_monitor, 0.9)

        stored = _stored(paged_monitor)
        assert stored.pagerduty_incident_open is True
        assert stored.pagerduty_incident_connection_id == pagerduty_connection.id

    def test_a_trigger_landing_during_a_resolve_keeps_the_incident_open(
        self, keyed_routing, paged_monitor, pagerduty_connection
    ):
        _open_incident(paged_monitor)

        def triggered_meanwhile(*args, **kwargs):
            monitor_utils._record_pagerduty_trigger(
                UserAlertMonitor.objects.get(pk=paged_monitor.pk),
                pagerduty_connection.id,
            )
            response = MagicMock(status_code=202)
            response.raise_for_status = MagicMock()
            return response

        with _other_senders(), _pagerduty_post(side_effect=triggered_meanwhile):
            _check(paged_monitor, 0.05)

        stored = _stored(paged_monitor)
        assert stored.pagerduty_incident_open is True
        assert stored.pagerduty_incident_connection_id == pagerduty_connection.id
