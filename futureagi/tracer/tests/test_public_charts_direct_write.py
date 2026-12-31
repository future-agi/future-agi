"""Direct-write routing contracts for the public Observe chart helpers."""

from __future__ import annotations

import inspect
from unittest import mock
from urllib.parse import urlencode

import pytest

from tracer.services.trajectdb import graph_dispatch
from tracer.utils.graphs_optimized import (
    SystemMetricGraphReadError,
)

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
EVAL_CONFIG_ID = "22222222-2222-4222-8222-222222222222"
WINDOW_FILTER = {
    "column_id": "created_at",
    "filter_config": {
        "filter_type": "datetime",
        "filter_op": "between",
        "filter_value": [
            "2026-07-24T02:43:12.000Z",
            "2026-07-31T06:59:59.000Z",
        ],
    },
}
FINAL_STATUS_FILTER = {
    "column_id": "final_status",
    "display_name": "final_status",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["Rechazado"],
        "col_type": "SPAN_ATTRIBUTE",
    },
}


@pytest.mark.unit
def test_public_chart_routes_have_no_full_window_latest_spans_collapse():
    source = inspect.getsource(graph_dispatch.fetch_all_system_metrics_ch)
    # One reader under one deadline, the one of the charts beside a list.
    assert "_charts(analytics,project_id,filters,interval,timeout_ms)" in source
    assert "ReadDeadline.start(timeout_ms)" in inspect.getsource(graph_dispatch._charts)
    assert "_read_or_refresh_exact_graph" not in source
    assert "read_graph_candidates" not in source


@pytest.mark.django_db
@mock.patch("tracer.views.charts.get_all_system_metrics")
def test_public_system_chart_returns_sanitized_retryable_error(
    get_metrics,
    auth_client,
    observe_project,
):
    get_metrics.side_effect = SystemMetricGraphReadError(
        "secret ClickHouse host and stack"
    )
    query = urlencode(
        {
            "project_id": str(observe_project.id),
            "interval": "day",
            "property": "average",
            "req_data_config": '{"id":"all","type":"SYSTEM_METRICS"}',
        }
    )

    response = auth_client.get(f"/tracer/charts/fetch_graph/?{query}")

    assert response.status_code == 503
    payload = str(response.json())
    assert "temporarily unavailable" in payload
    assert "secret ClickHouse host" not in payload
