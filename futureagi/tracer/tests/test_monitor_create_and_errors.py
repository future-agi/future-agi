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
    api_client, user, organization, workspace
):
    project = _observe_project(organization, workspace)
    api_client.force_authenticate(user=user)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    payload = {
        "name": f"LLM Latency Alert {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
        "alert_frequency": "hourly",
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "warning_threshold_value": 1.5,
        "critical_threshold_value": 3.0,
        "notification_emails": ["alerts@example.test"],
    }

    resp = api_client.post(ALERTS_URL, payload, format="json", **headers)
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
        err_resp = api_client.post(
            ALERTS_URL,
            {**payload, "name": f"Exploding Alert {uuid.uuid4().hex[:6]}"},
            format="json",
            **headers,
        )

    assert err_resp.status_code == 500, err_resp.content
    body_text = err_resp.content.decode("utf-8")
    assert secret_detail not in body_text
    assert "Failed to create alert" in body_text
