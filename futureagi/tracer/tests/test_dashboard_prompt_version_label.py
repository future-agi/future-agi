"""The Prompt Version picker offers the value the dashboard filter compares."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.services.clickhouse import filter_value_counts
from tracer.services.clickhouse import filter_value_reads as reads
from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.query_builders.expressions import (
    prompt_version_label_expr,
)

NOW = datetime(2026, 8, 1, 12, 0, tzinfo=UTC)
PROJECT_ID = "00000000-0000-4000-8000-000000000001"
SPAN_LABEL = prompt_version_label_expr("prompt_version_id")
PICKER_LABEL = prompt_version_label_expr("latest_spans.raw_value")


@pytest.mark.unit
def test_label_joins_name_and_version_once_and_blanks_unknown_ids():
    assert "' v'" not in SPAN_LABEL
    assert SPAN_LABEL.startswith("if(dictHas('prompt_dict', ifNull(prompt_version_id")
    assert "'template_version'" in SPAN_LABEL
    assert SPAN_LABEL.endswith(", '')")


@pytest.mark.unit
def test_picker_counts_filter_breakdown_and_source_share_one_label():
    assert DashboardQueryBuilder._STRING_FILTER_COL["prompt_version"] == SPAN_LABEL
    assert DashboardQueryBuilder._BREAKDOWN_COL_MAP["prompt_version"] == SPAN_LABEL
    spec = reads.system_metric_url_source_spec("prompt_version")
    assert spec is not None and spec[0] == SPAN_LABEL
    assert reads._system_value_expression("prompt_version") == (PICKER_LABEL, "")
    assert PICKER_LABEL in filter_value_counts._query("prompt_version")


@pytest.mark.unit
@pytest.mark.parametrize("cursor", [False, True])
def test_picker_read_selects_the_full_label(cursor):
    class Analytics:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def execute_ch_query(self, query, params, **kwargs):
            self.calls.append(query)
            return SimpleNamespace(data=[{"val": "Support Bot v1"}])

    analytics = Analytics()
    if cursor:
        page = reads.read_span_system_filter_value_cursor_page(
            analytics,
            project_ids=[PROJECT_ID],
            metric_name="prompt_version",
            page_size=1,
            window_start=NOW - timedelta(days=1),
            window_end=NOW,
        )
    else:
        page = reads.read_span_system_filter_values(
            analytics, project_ids=[PROJECT_ID], metric_name="prompt_version", now=NOW
        )
    assert page.values == ("Support Bot v1",)
    assert analytics.calls
    for query in analytics.calls:
        assert PICKER_LABEL in query


@pytest.mark.unit
def test_widget_filter_compares_the_picked_label():
    config = {
        "project_ids": [str(uuid4())],
        "organization_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "granularity": "day",
        "time_range": {
            "custom_start": "2026-01-01T00:00:00Z",
            "custom_end": "2026-07-01T00:00:00Z",
        },
        "metrics": [
            {
                "id": "latency",
                "name": "latency",
                "type": "system_metric",
                "aggregation": "avg",
            }
        ],
        "filters": [
            {
                "metric_type": "system_metric",
                "metric_name": "prompt_version",
                "operator": "contains",
                "value": ["Support Bot v1"],
            }
        ],
        "breakdowns": [],
    }

    sql, params, _metric = DashboardQueryBuilder(config).build_all_queries()[0]

    key = next(k for k, v in params.items() if "Support Bot v1" in str(v))
    assert f"{SPAN_LABEL} IN %({key})s" in sql
    assert "' v', dictGetOrDefault('prompt_dict', 'template_version'" not in sql


@pytest.mark.unit
@pytest.mark.parametrize(
    "dimension", ["prompt_name", "prompt_version", "prompt_label", "user_id_type"]
)
def test_eval_widget_breakdown_shows_the_label_its_filter_compares(dimension):
    config = {
        "organization_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "time_range": {
            "start": "2026-08-01T00:00:00Z",
            "end": "2026-08-02T00:00:00Z",
        },
        "granularity": "hour",
        "metrics": [
            {
                "type": "eval_metric",
                "name": str(uuid4()),
                "output_type": "SCORE",
                "aggregation": "count",
            }
        ],
        "breakdowns": [{"name": dimension, "type": "system_metric"}],
        "filters": [],
    }
    builder = DashboardQueryBuilder(config)

    sql, _params, _metric = builder.build_all_queries()[0]

    expression = builder._breakdown_column_expression(dimension)
    assert expression is not None
    label = builder._qualify_span_expression(expression, "s")
    assert f"toString({label})" in sql
    if dimension == "prompt_version":
        assert "dictHas('prompt_dict'" in label
        assert "toString(s.prompt_version_id)" not in sql
