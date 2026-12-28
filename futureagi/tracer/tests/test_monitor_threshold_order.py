"""Regression tests for percentage-change vs static alert threshold ordering."""

from __future__ import annotations

import uuid

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.monitor import MonitorMetricTypeChoices, UserAlertMonitor
from tracer.models.project import Project
from tracer.serializers.monitor import PCT_ORDER_MESSAGE

pytestmark = [pytest.mark.django_db]

ALERTS_URL = "/tracer/user-alerts/"


def _observe_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Alerts Order {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _headers(organization, workspace):
    return {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }


def _payload(project, **overrides):
    base = {
        "name": f"Threshold Order Alert {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
        "alert_frequency": 60,
        "threshold_type": "percentage_change",
        "threshold_operator": "less_than",
        "auto_threshold_time_window": 1440,
        "critical_threshold_value": 50,
        "warning_threshold_value": 20,
        "notification_emails": ["alerts@example.test"],
    }
    base.update(overrides)
    return base


def test_percentage_change_below_requires_critical_greater_than_warning(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace)
    headers = _headers(organization, workspace)

    ok_resp = auth_client.post(
        ALERTS_URL,
        _payload(project, critical_threshold_value=50, warning_threshold_value=20),
        format="json",
        **headers,
    )
    assert ok_resp.status_code == 200, ok_resp.content

    bad_below = auth_client.post(
        ALERTS_URL,
        _payload(project, critical_threshold_value=20, warning_threshold_value=50),
        format="json",
        **headers,
    )
    assert bad_below.status_code == 400, bad_below.content
    assert PCT_ORDER_MESSAGE in bad_below.content.decode("utf-8")

    bad_above = auth_client.post(
        ALERTS_URL,
        _payload(
            project,
            threshold_operator="greater_than",
            critical_threshold_value=20,
            warning_threshold_value=50,
        ),
        format="json",
        **headers,
    )
    assert bad_above.status_code == 400, bad_above.content
    assert PCT_ORDER_MESSAGE in bad_above.content.decode("utf-8")


def test_legacy_inverted_percentage_row_allows_unrelated_patch_but_rejects_put(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace)
    headers = _headers(organization, workspace)
    legacy_monitor = UserAlertMonitor.no_workspace_objects.create(
        name=f"Legacy Pct Below {uuid.uuid4().hex[:6]}",
        project=project,
        organization=organization,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
        alert_frequency=60,
        threshold_type="percentage_change",
        threshold_operator="less_than",
        auto_threshold_time_window=1440,
        critical_threshold_value=20,
        warning_threshold_value=50,
        notification_emails=["alerts@example.test"],
    )
    detail_url = f"{ALERTS_URL}{legacy_monitor.id}/"

    patch_resp = auth_client.patch(
        detail_url, {"is_mute": True}, format="json", **headers
    )
    assert patch_resp.status_code == 200, patch_resp.content
    legacy_monitor.refresh_from_db()
    assert legacy_monitor.is_mute is True

    put_resp = auth_client.put(
        detail_url,
        _payload(
            project,
            name=legacy_monitor.name,
            critical_threshold_value=20,
            warning_threshold_value=50,
        ),
        format="json",
        **headers,
    )
    assert put_resp.status_code == 400, put_resp.content
    assert PCT_ORDER_MESSAGE in put_resp.content.decode("utf-8")


def test_static_threshold_ordering_rules_remain_unchanged(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace)
    headers = _headers(organization, workspace)

    static_below_ok = auth_client.post(
        ALERTS_URL,
        _payload(
            project,
            threshold_type="static",
            threshold_operator="less_than",
            critical_threshold_value=20,
            warning_threshold_value=50,
        ),
        format="json",
        **headers,
    )
    assert static_below_ok.status_code == 200, static_below_ok.content

    static_below_bad = auth_client.post(
        ALERTS_URL,
        _payload(
            project,
            threshold_type="static",
            threshold_operator="less_than",
            critical_threshold_value=50,
            warning_threshold_value=20,
        ),
        format="json",
        **headers,
    )
    assert static_below_bad.status_code == 400, static_below_bad.content

    static_above_ok = auth_client.post(
        ALERTS_URL,
        _payload(
            project,
            threshold_type="static",
            threshold_operator="greater_than",
            critical_threshold_value=50,
            warning_threshold_value=20,
        ),
        format="json",
        **headers,
    )
    assert static_above_ok.status_code == 200, static_above_ok.content

    static_above_bad = auth_client.post(
        ALERTS_URL,
        _payload(
            project,
            threshold_type="static",
            threshold_operator="greater_than",
            critical_threshold_value=20,
            warning_threshold_value=50,
        ),
        format="json",
        **headers,
    )
    assert static_above_bad.status_code == 400, static_above_bad.content
