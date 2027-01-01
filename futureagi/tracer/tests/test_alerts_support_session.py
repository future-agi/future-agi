"""Alert mutations and test sends reject support sessions."""

from unittest.mock import patch

import pytest
from rest_framework import status

from accounts.services.sos_service import start_sos_session
from tfc.tests.sign_in import SignedInClient
from tracer.models.feed_alert import ErrorFeedAlertRule, FeedAlertTrigger
from tracer.models.monitor import UserAlertMonitor

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _support_client(user, workspace):
    access = start_sos_session(user, source="alert-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _metric_payload(project):
    return {
        "kind": "metric",
        "name": "Latency threshold",
        "project": str(project.id),
        "metric_type": "span_response_time",
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "critical_threshold_value": 1,
        "notification_emails": ["alerts@example.com"],
    }


def _saved_metric(organization, workspace, user, project):
    return UserAlertMonitor.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        created_by=user,
        name="Saved metric alert",
        metric_type="span_response_time",
        threshold_type="static",
        threshold_operator="greater_than",
        critical_threshold_value=1,
        alert_frequency=60,
    )


def _saved_rule(organization, workspace, user, project):
    return ErrorFeedAlertRule.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        project=project,
        created_by=user,
        name="Saved Error Feed alert",
        trigger_type=FeedAlertTrigger.NEW_ISSUE,
        slack_enabled=False,
        email_enabled=False,
        slack_channel_id="",
        slack_channel_name="",
    )


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert response.json()["code"] == "support_session"


@pytest.mark.parametrize("operation", ["create", "patch", "delete", "test"])
def test_support_session_cannot_mutate_or_test_alerts(
    operation, user, organization, workspace, observe_project
):
    client = _support_client(user, workspace)
    monitor = (
        _saved_metric(organization, workspace, user, observe_project)
        if operation in {"patch", "delete"}
        else None
    )
    rule = (
        _saved_rule(organization, workspace, user, observe_project)
        if operation == "test"
        else None
    )
    metric_count = UserAlertMonitor.no_workspace_objects.filter(
        organization=organization
    ).count()

    with patch("tracer.views.alerts.test_rule") as test_rule:
        if operation == "create":
            response = client.post(
                "/tracer/alerts/",
                _metric_payload(observe_project),
                format="json",
            )
        elif operation == "patch":
            response = client.patch(
                f"/tracer/alerts/metric/{monitor.id}/",
                {"name": "Changed by support"},
                format="json",
            )
        elif operation == "delete":
            response = client.delete(f"/tracer/alerts/metric/{monitor.id}/")
        else:
            response = client.post(
                f"/tracer/alerts/error_feed/{rule.id}/test/",
                {},
                format="json",
            )

    _assert_refused(response)
    test_rule.assert_not_called()

    if operation == "create":
        assert (
            UserAlertMonitor.no_workspace_objects.filter(
                organization=organization
            ).count()
            == metric_count
        )
    elif operation == "patch":
        monitor.refresh_from_db()
        assert monitor.name == "Saved metric alert"
    elif operation == "delete":
        monitor.refresh_from_db()
        assert monitor.deleted is False
    else:
        assert ErrorFeedAlertRule.no_workspace_objects.filter(pk=rule.id).exists()


def test_support_session_can_read_alerts(
    user, organization, workspace, observe_project
):
    monitor = _saved_metric(organization, workspace, user, observe_project)
    client = _support_client(user, workspace)

    listed = client.get("/tracer/alerts/?kind=metric")
    retrieved = client.get(f"/tracer/alerts/metric/{monitor.id}/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert retrieved.status_code == status.HTTP_200_OK, retrieved.content


def test_authenticated_workspace_writer_can_mutate_and_test_alerts(
    auth_client, user, organization, workspace, observe_project, monkeypatch
):
    monkeypatch.setattr(
        "tfc.ee_gating.check_ee_can_create", lambda *args, **kwargs: None
    )

    created = auth_client.post(
        "/tracer/alerts/",
        _metric_payload(observe_project),
        format="json",
    )
    assert created.status_code == status.HTTP_201_CREATED, created.content
    monitor_id = created.json()["result"]["id"]

    patched = auth_client.patch(
        f"/tracer/alerts/metric/{monitor_id}/",
        {"name": "Updated metric alert"},
        format="json",
    )
    assert patched.status_code == status.HTTP_200_OK, patched.content
    assert (
        UserAlertMonitor.no_workspace_objects.get(pk=monitor_id).name
        == "Updated metric alert"
    )

    deleted = auth_client.delete(f"/tracer/alerts/metric/{monitor_id}/")
    assert deleted.status_code == status.HTTP_200_OK, deleted.content
    assert not UserAlertMonitor.no_workspace_objects.filter(pk=monitor_id).exists()

    rule = _saved_rule(organization, workspace, user, observe_project)
    with patch(
        "tracer.views.alerts.test_rule",
        return_value={"sent": True, "slack_ts": ""},
    ) as test_rule:
        tested = auth_client.post(
            f"/tracer/alerts/error_feed/{rule.id}/test/",
            {},
            format="json",
        )

    assert tested.status_code == status.HTTP_200_OK, tested.content
    test_rule.assert_called_once()
