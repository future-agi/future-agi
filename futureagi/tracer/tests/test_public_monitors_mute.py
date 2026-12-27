"""Tests for public monitor mute and unmute Slack destination validation."""

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.ai_model import AIModel
from tracer.models.monitor import UserAlertMonitor
from tracer.models.project import Project
from tracer.services.public_query.monitors import set_muted

pytestmark = pytest.mark.django_db

INVALID_SLACK_URL = "https://example.com/hook"


def _api_key_headers(organization, user, workspace=None):
    key = OrgApiKey.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        user=user,
        type="user",
        enabled=True,
    )
    return {
        "HTTP_X_API_KEY": key.api_key,
        "HTTP_X_SECRET_KEY": key.secret_key,
    }


def _unmute_url(project, monitor):
    return f"/tracer/public/v1/projects/{project.id}/monitors/{monitor.id}/unmute/"


def _mute_url(project, monitor):
    return f"/tracer/public/v1/projects/{project.id}/monitors/{monitor.id}/mute/"


def test_unmute_refuses_invalid_slack_destination(
    organization, workspace, user, observe_project, user_alert_monitor
):
    UserAlertMonitor.all_objects.filter(pk=user_alert_monitor.pk).update(
        is_mute=True,
        slack_webhook_url=INVALID_SLACK_URL,
    )
    client = APIClient()
    resp = client.post(
        _unmute_url(observe_project, user_alert_monitor),
        **_api_key_headers(organization, user, workspace),
    )

    assert resp.status_code == 400
    body = resp.json()
    assert body.get("code") == "invalid_slack_destination"
    assert INVALID_SLACK_URL not in resp.content.decode("utf-8")
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True


def test_unmute_with_valid_slack_destination_enables(
    organization, workspace, user, observe_project, user_alert_monitor
):
    UserAlertMonitor.all_objects.filter(pk=user_alert_monitor.pk).update(is_mute=True)
    client = APIClient()
    resp = client.post(
        _unmute_url(observe_project, user_alert_monitor),
        **_api_key_headers(organization, user, workspace),
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["muted"] is False
    assert "slack" in data["channels"]
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is False


def test_mute_with_invalid_slack_destination_still_mutes(
    organization, workspace, user, observe_project, user_alert_monitor
):
    UserAlertMonitor.all_objects.filter(pk=user_alert_monitor.pk).update(
        is_mute=False,
        slack_webhook_url=INVALID_SLACK_URL,
    )
    client = APIClient()
    resp = client.post(
        _mute_url(observe_project, user_alert_monitor),
        **_api_key_headers(organization, user, workspace),
    )

    assert resp.status_code == 200
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True


def test_unmute_without_slack_destination_enables(
    organization, workspace, user, observe_project, user_alert_monitor
):
    UserAlertMonitor.all_objects.filter(pk=user_alert_monitor.pk).update(
        is_mute=True,
        slack_webhook_url="",
        notification_emails=["alerts@example.com"],
    )
    client = APIClient()
    resp = client.post(
        _unmute_url(observe_project, user_alert_monitor),
        **_api_key_headers(organization, user, workspace),
    )

    assert resp.status_code == 200
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is False


def test_scope_mismatch_null_workspace_monitor(organization, user):
    other_ws = Workspace.objects.create(
        organization=organization,
        name="Non-Default Workspace",
        is_default=False,
    )
    WorkspaceMembership.no_workspace_objects.create(
        workspace=other_ws,
        user=user,
        role="admin",
        is_active=True,
    )
    project = Project.no_workspace_objects.create(
        organization=organization,
        workspace=other_ws,
        name="Other WS Observe Project",
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    monitor = UserAlertMonitor.no_workspace_objects.create(
        organization=organization,
        workspace=None,
        project=project,
        name="Legacy Null-WS Monitor",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=0.1,
        alert_frequency=60,
        is_mute=False,
    )
    UserAlertMonitor.no_workspace_objects.filter(pk=monitor.pk).update(
        slack_webhook_url=INVALID_SLACK_URL,
    )
    headers = _api_key_headers(organization, user, other_ws)
    client = APIClient()

    mute_resp = client.post(_mute_url(project, monitor), **headers)
    assert mute_resp.status_code == 200
    monitor = UserAlertMonitor.no_workspace_objects.get(pk=monitor.pk)
    assert monitor.is_mute is True

    unmute_resp = client.post(_unmute_url(project, monitor), **headers)
    assert unmute_resp.status_code == 400
    assert unmute_resp.json().get("code") == "invalid_slack_destination"
    monitor = UserAlertMonitor.no_workspace_objects.get(pk=monitor.pk)
    assert monitor.is_mute is True


def test_set_muted_service_refuses_invalid_slack_destination(
    observe_project, user_alert_monitor
):
    UserAlertMonitor.all_objects.filter(pk=user_alert_monitor.pk).update(
        is_mute=True,
        slack_webhook_url=INVALID_SLACK_URL,
    )

    with pytest.raises(DjangoValidationError):
        set_muted(observe_project, user_alert_monitor.id, False)

    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.is_mute is True
