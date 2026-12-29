"""Regression tests for UserAlertMonitor creation and safe 500 error handling (OME-1810)."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.monitor import MonitorMetricTypeChoices, UserAlertMonitor
from tracer.models.project import Project
from tracer.serializers.monitor import UserAlertMonitorSerializer

pytestmark = [pytest.mark.django_db]

ALERTS_URL = "/tracer/user-alerts/"


def _observe_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Alerts Observe {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def test_create_derived_metric_monitor_and_generic_500_on_unexpected_error(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    payload = {
        "name": f"LLM Latency Alert {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
        "alert_frequency": 60,
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "warning_threshold_value": 1.5,
        "critical_threshold_value": 3.0,
        "notification_emails": ["alerts@example.test"],
    }

    resp = auth_client.post(ALERTS_URL, payload, format="json", **headers)
    assert resp.status_code == 200, resp.content
    assert UserAlertMonitor.objects.filter(
        name=payload["name"],
        project=project,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
    ).exists()

    # Unexpected server exception must return a generic 500 without leaking str(e).
    secret_detail = "internal-db-dsn-should-never-leak-9f8e7d"
    with patch.object(
        UserAlertMonitorSerializer,
        "save",
        side_effect=RuntimeError(secret_detail),
    ):
        err_resp = auth_client.post(
            ALERTS_URL,
            {**payload, "name": f"Exploding Alert {uuid.uuid4().hex[:6]}"},
            format="json",
            **headers,
        )

    assert err_resp.status_code == 500, err_resp.content
    body_text = err_resp.content.decode("utf-8")
    assert secret_detail not in body_text
    assert "Failed to create alert" in body_text


def test_annotation_score_rejected_on_create_preview_duplicate_and_type_change(
    auth_client, organization, workspace, user
):
    project = _observe_project(organization, workspace)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    base_payload = {
        "name": f"Feedback Score Alert {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
        "alert_frequency": 5,
        "threshold_type": "static",
        "threshold_operator": "less_than",
        "critical_threshold_value": 0.7,
        "notification_emails": ["alerts@example.test"],
    }

    # 1. Creating a new annotation_score alert returns 400 and persists no row.
    create_resp = auth_client.post(ALERTS_URL, base_payload, format="json", **headers)
    assert create_resp.status_code == 400, create_resp.content
    assert "metric_type" in str(create_resp.json())
    assert not UserAlertMonitor.objects.filter(
        name=base_payload["name"], project=project
    ).exists()

    # 2. Previewing a new annotation_score alert also returns 400.
    preview_resp = auth_client.post(
        f"{ALERTS_URL}preview-graph/",
        base_payload,
        format="json",
        **headers,
    )
    assert preview_resp.status_code == 400, preview_resp.content

    # 3. Existing annotation_score row (ORM-created) remains muteable and editable.
    legacy_monitor = UserAlertMonitor.objects.create(
        name=f"Legacy Feedback {uuid.uuid4().hex[:6]}",
        project=project,
        organization=organization,
        workspace=workspace,
        created_by=user,
        metric_type=MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
        alert_frequency=5,
        threshold_type="static",
        threshold_operator="less_than",
        critical_threshold_value=0.7,
        notification_emails=["alerts@example.test"],
    )
    mute_resp = auth_client.patch(
        f"{ALERTS_URL}{legacy_monitor.id}/",
        {"is_mute": True},
        format="json",
        **headers,
    )
    assert mute_resp.status_code == 200, mute_resp.content
    legacy_monitor.refresh_from_db()
    assert legacy_monitor.is_mute is True

    rename_payload = {
        **base_payload,
        "name": f"Legacy Feedback Renamed {uuid.uuid4().hex[:6]}",
    }
    rename_resp = auth_client.patch(
        f"{ALERTS_URL}{legacy_monitor.id}/",
        rename_payload,
        format="json",
        **headers,
    )
    assert rename_resp.status_code == 200, rename_resp.content
    legacy_monitor.refresh_from_db()
    assert legacy_monitor.name == rename_payload["name"]

    # 4. Duplicating an existing annotation_score row returns 400 and makes no copy.
    dup_name = f"Legacy Feedback Copy {uuid.uuid4().hex[:6]}"
    dup_resp = auth_client.post(
        f"{ALERTS_URL}duplicate/",
        {"id": str(legacy_monitor.id), "name": dup_name},
        format="json",
        **headers,
    )
    assert dup_resp.status_code == 400, dup_resp.content
    assert not UserAlertMonitor.objects.filter(name=dup_name, project=project).exists()

    # 5. Changing an existing count_of_errors row to annotation_score returns 400.
    other_monitor = UserAlertMonitor.objects.create(
        name=f"Error Count {uuid.uuid4().hex[:6]}",
        project=project,
        organization=organization,
        workspace=workspace,
        created_by=user,
        metric_type=MonitorMetricTypeChoices.COUNT_OF_ERRORS.value,
        alert_frequency=5,
        threshold_type="static",
        threshold_operator="greater_than",
        critical_threshold_value=5.0,
        notification_emails=["alerts@example.test"],
    )
    change_resp = auth_client.patch(
        f"{ALERTS_URL}{other_monitor.id}/",
        {"metric_type": MonitorMetricTypeChoices.ANNOTATION_SCORE.value},
        format="json",
        **headers,
    )
    assert change_resp.status_code == 400, change_resp.content
    other_monitor.refresh_from_db()
    assert other_monitor.metric_type == MonitorMetricTypeChoices.COUNT_OF_ERRORS.value
