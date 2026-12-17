"""Real-DB tests for monitor creation across all system metrics, preview-graph,
and bulk selection / mute / delete actions."""

from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

from model_hub.models.ai_model import AIModel
from tracer.models.monitor import MonitorMetricTypeChoices, UserAlertMonitor
from tracer.models.project import Project

pytestmark = [pytest.mark.django_db]

ALERTS_URL = "/tracer/user-alerts/"
LIST_MONITORS_URL = "/tracer/user-alerts/list_monitors/"
PREVIEW_GRAPH_URL = "/tracer/user-alerts/preview-graph/"
BULK_MUTE_URL = "/tracer/user-alerts/bulk-mute/"

SYSTEM_METRIC_TYPES = [
    MonitorMetricTypeChoices.COUNT_OF_ERRORS.value,
    MonitorMetricTypeChoices.ERROR_RATES_FOR_FUNCTION_CALLING.value,
    MonitorMetricTypeChoices.ERROR_FREE_SESSION_RATES.value,
    MonitorMetricTypeChoices.SERVICE_PROVIDER_ERROR_RATES.value,
    MonitorMetricTypeChoices.LLM_API_FAILURE_RATES.value,
    MonitorMetricTypeChoices.SPAN_RESPONSE_TIME.value,
    MonitorMetricTypeChoices.LLM_RESPONSE_TIME.value,
    MonitorMetricTypeChoices.TOKEN_USAGE.value,
    MonitorMetricTypeChoices.DAILY_TOKENS_SPENT.value,
    MonitorMetricTypeChoices.MONTHLY_TOKENS_SPENT.value,
    MonitorMetricTypeChoices.DAILY_COST.value,
]


def _observe_project(organization, workspace):
    return Project.no_workspace_objects.create(
        name=f"Observe Alerts {uuid.uuid4().hex[:6]}",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _alert_payload(project, metric_type: str, *, name: str | None = None) -> dict:
    return {
        "name": name or f"Monitor {metric_type} {uuid.uuid4().hex[:6]}",
        "project": str(project.id),
        "metric_type": metric_type,
        "alert_frequency": 60,
        "threshold_type": "static",
        "threshold_operator": "greater_than",
        "warning_threshold_value": 1.0,
        "critical_threshold_value": 5.0,
        "notification_emails": ["alerts@example.test"],
    }


@pytest.mark.parametrize("metric_type", SYSTEM_METRIC_TYPES)
def test_create_and_preview_graph_succeed_for_every_system_metric_type(
    auth_client, organization, workspace, metric_type
):
    project = _observe_project(organization, workspace)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    payload = _alert_payload(project, metric_type)

    with patch(
        "tracer.views.monitor.get_graph_data",
        return_value=[{"timestamp": "2026-12-12T00:00:00Z", "value": 0.5}],
    ) as mock_graph:
        preview_resp = auth_client.post(
            PREVIEW_GRAPH_URL, payload, format="json", **headers
        )
    assert preview_resp.status_code == 200, preview_resp.content
    mock_graph.assert_called_once()

    create_resp = auth_client.post(ALERTS_URL, payload, format="json", **headers)
    assert create_resp.status_code == 200, create_resp.content
    assert UserAlertMonitor.objects.filter(
        name=payload["name"],
        project=project,
        metric_type=metric_type,
        deleted=False,
    ).exists()


def test_monitor_bulk_mute_unmute_and_select_all_exclude_delete(
    auth_client, organization, workspace
):
    project = _observe_project(organization, workspace)
    headers = {
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
        "HTTP_X_WORKSPACE_ID": str(workspace.id),
    }

    p1 = _alert_payload(
        project,
        MonitorMetricTypeChoices.LLM_RESPONSE_TIME.value,
        name=f"Alpha Monitor {uuid.uuid4().hex[:6]}",
    )
    p2 = _alert_payload(
        project,
        MonitorMetricTypeChoices.COUNT_OF_ERRORS.value,
        name=f"Beta Monitor {uuid.uuid4().hex[:6]}",
    )

    assert auth_client.post(ALERTS_URL, p1, format="json", **headers).status_code == 200
    assert auth_client.post(ALERTS_URL, p2, format="json", **headers).status_code == 200

    alpha = UserAlertMonitor.objects.get(name=p1["name"], deleted=False)
    beta = UserAlertMonitor.objects.get(name=p2["name"], deleted=False)

    list_resp = auth_client.get(LIST_MONITORS_URL, **headers)
    assert list_resp.status_code == 200, list_resp.content

    # Bulk mute both via select_all
    mute_resp = auth_client.post(
        BULK_MUTE_URL,
        {"select_all": True, "is_mute": True},
        format="json",
        **headers,
    )
    assert mute_resp.status_code == 200, mute_resp.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.is_mute is True
    assert beta.is_mute is True

    # Bulk unmute via explicit ids
    unmute_resp = auth_client.post(
        BULK_MUTE_URL,
        {"ids": [str(alpha.id), str(beta.id)], "is_mute": False},
        format="json",
        **headers,
    )
    assert unmute_resp.status_code == 200, unmute_resp.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.is_mute is False
    assert beta.is_mute is False

    # Bulk delete via select_all + exclude_ids keeps beta intact and soft-deletes alpha
    delete_resp = auth_client.delete(
        ALERTS_URL,
        {"select_all": True, "exclude_ids": [str(beta.id)]},
        format="json",
        **headers,
    )
    assert delete_resp.status_code == 200, delete_resp.content
    alpha.refresh_from_db()
    beta.refresh_from_db()
    assert alpha.deleted is True
    assert beta.deleted is False


def test_daily_cost_monitor_builds_clickhouse_cost_queries_and_daily_window():
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from tracer.services.clickhouse.query_builders.monitor_metrics import (
        MonitorMetricsQueryBuilder,
    )
    from tracer.utils.monitor import get_interval_kind

    builder = MonitorMetricsQueryBuilder(project_id=str(uuid.uuid4()))
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    start = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

    val_sql, _ = builder.build_metric_value_query(
        MonitorMetricTypeChoices.DAILY_COST, start, now
    )
    assert "SELECT NULL AS value" not in val_sql
    assert "sum(toFloat64(cost))" in val_sql
    assert "countIf(cost != 0)" in val_sql

    stats_sql, _ = builder.build_historical_stats_query(
        MonitorMetricTypeChoices.DAILY_COST, start, now, interval_kind="day"
    )
    assert "SELECT NULL AS mean" not in stats_sql
    assert "sum(toFloat64(cost))" in stats_sql

    ts_sql, _ = builder.build_time_series_query(
        MonitorMetricTypeChoices.DAILY_COST, start, now, 3600
    )
    assert "WHERE 1 = 0" not in ts_sql
    assert "sum(toFloat64(cost))" in ts_sql

    fake_monitor = SimpleNamespace(
        metric_type=MonitorMetricTypeChoices.DAILY_COST,
        alert_frequency=5,
    )
    assert get_interval_kind(fake_monitor) == "day"
