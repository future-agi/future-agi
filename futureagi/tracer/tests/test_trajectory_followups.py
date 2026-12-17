"""A dashboard JSON-attribute filter on a promoted content key is refused.

On an items_v1 span the collector moves the promoted content attribute out of
``attributes_extra`` and writes sentinel keys in its place, so a JSON array or
map filter on that key has no exact SQL while the trajectory store is
readable. The public dashboard read prepares its trace metrics with the
latest-state builder; that preparation refuses such a filter before any
statement runs, and the dashboard query action answers the refusal with its
503 (``_dashboard_api_read_unavailable``).

Every case pins the read state and the compacted scope, so nothing here probes
ClickHouse; a network connection fails the test.
"""

from __future__ import annotations

import socket

import pytest

from tracer.services.clickhouse.v2 import trajectory_sql
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.services.clickhouse.v2.trajectory_hydration import (
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    pinned_read_state,
)
from tracer.views.dashboard import DashboardViewSet, _dashboard_api_read_unavailable

pytestmark = pytest.mark.unit

PROJECT = "11111111-1111-4111-8111-111111111111"
PROMOTED_KEY = "input.value"


@pytest.fixture(autouse=True)
def _offline_compacted_scope(monkeypatch):
    def forbidden(*_args, **_kwargs):
        pytest.fail("the dashboard refusal test attempted a network connection")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    trajectory_sql.reset_compacted_scope_cache()
    with trajectory_sql.pinned_compacted_scope(True):
        yield
    trajectory_sql.reset_compacted_scope_cache()


def _text_filter():
    return {
        "metric_type": "custom_attribute",
        "metric_name": "workflow_stage",
        "operator": "in",
        "value": ["intake"],
        "attribute_type": "string",
        "source": "traces",
        "canonical_filter": {
            "column_id": "workflow_stage",
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["intake"],
                "attribute_value_types": ["string"],
            },
        },
    }


def _json_filter(kind, value):
    return {
        "metric_type": "custom_attribute",
        "metric_name": PROMOTED_KEY,
        "attribute_type": "string",
        "source": "traces",
        "canonical_filter": {
            "column_id": PROMOTED_KEY,
            "filter_config": {
                "col_type": "SPAN_ATTRIBUTE",
                "filter_type": kind,
                "filter_op": "contains",
                "filter_value": value,
            },
        },
    }


def _public_trace_builder(*filters):
    """The trace builder as the public dashboard read prepares it."""
    builder = DashboardQueryBuilderV2(
        {
            "project_ids": [PROJECT],
            "granularity": "day",
            "time_range": {"preset": "30D"},
            "metrics": [
                {
                    "id": "latency",
                    "name": "latency",
                    "type": "system_metric",
                    "source": "traces",
                    "aggregation": "avg",
                }
            ],
            "filters": list(filters),
            "breakdowns": [],
        }
    )
    builder._latest_state_spans_required = True
    return builder


@pytest.mark.parametrize(
    ("kind", "value"), [("array", ["search"]), ("map", {"tool": "search"})]
)
def test_json_filter_on_a_promoted_key_answers_503_while_ready(kind, value):
    builder = _public_trace_builder(_text_filter(), _json_filter(kind, value))
    with (
        pinned_read_state(TrajectoryReadState.READY),
        pytest.raises(TrajectoryHydrationUnavailable) as caught,
    ):
        DashboardViewSet._prepare_metric_queries(builder)

    assert caught.value.code == "logical_attribute_unsupported:json_attribute_filter"
    assert not caught.value.retryable
    # The dashboard query action answers exactly these failures with its 503.
    assert _dashboard_api_read_unavailable(caught.value)


def test_json_filter_on_a_promoted_key_compiles_while_not_ready():
    builder = _public_trace_builder(_text_filter(), _json_filter("array", ["search"]))
    with pinned_read_state(TrajectoryReadState.NOT_READY):
        prepared = DashboardViewSet._prepare_metric_queries(builder)

    assert len(prepared) == 1
    _metric, sql, _params = prepared[0]
    assert "attributes_extra" in sql
