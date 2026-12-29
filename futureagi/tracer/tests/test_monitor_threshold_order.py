"""Regression tests for percentage-change vs static alert threshold ordering."""

from __future__ import annotations

import uuid

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.monitor import MonitorMetricTypeChoices, UserAlertMonitor
from tracer.models.project import Project
from tracer.serializers.monitor import PCT_ORDER_MESSAGE, UserAlertMonitorSerializer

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


def _non_finite_warning_monitor(organization, workspace, *, operator, warning):
    project = _observe_project(organization, workspace)
    return UserAlertMonitor.no_workspace_objects.create(
        name=f"Non-finite Warning {uuid.uuid4().hex[:6]}",
        project=project,
        organization=organization,
        metric_type=MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
        alert_frequency=60,
        threshold_type="static",
        threshold_operator=operator,
        critical_threshold_value=5,
        warning_threshold_value=warning,
        notification_emails=_payload(project)["notification_emails"],
    )


def _form_update(monitor, **overrides):
    """The fields the alert form sends on an update that leaves Warning out."""
    data = {
        "name": monitor.name,
        "threshold_type": monitor.threshold_type,
        "threshold_operator": monitor.threshold_operator,
        "critical_threshold_value": monitor.critical_threshold_value,
    }
    data.update(overrides)
    return UserAlertMonitorSerializer(monitor, data=data, partial=True)


@pytest.mark.parametrize("warning", [float("inf"), float("nan")])
def test_update_leaving_out_stored_non_finite_warning_skips_order_check(
    organization, workspace, warning
):
    monitor = _non_finite_warning_monitor(
        organization, workspace, operator="greater_than", warning=warning
    )

    rename = _form_update(monitor, name=f"{monitor.name} renamed")
    assert rename.is_valid(), rename.errors

    new_critical = _form_update(monitor, critical_threshold_value=7)
    assert new_critical.is_valid(), new_critical.errors


def test_operator_flip_leaving_out_stored_infinite_warning_is_allowed(
    organization, workspace
):
    monitor = _non_finite_warning_monitor(
        organization, workspace, operator="less_than", warning=float("inf")
    )

    flip = _form_update(monitor, threshold_operator="greater_than")
    assert flip.is_valid(), flip.errors


def test_update_sending_non_finite_warning_still_checks_order(organization, workspace):
    monitor = _non_finite_warning_monitor(
        organization, workspace, operator="greater_than", warning=float("inf")
    )

    resent = _form_update(monitor, warning_threshold_value="inf")
    assert not resent.is_valid()
