"""Regression tests for multi-field breakdowns on custom-attribute dashboard metrics."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_recording_value_surfaces_gate import (
    ORG_ID,
    PROJECT_ID,
    RECORDING_URL_KEPT,
    RECORDING_URL_WITHHELD,
    WORKSPACE_ID,
    _standard_store,
    _stub_recording_visibility,
)

pytestmark = pytest.mark.unit


def _custom_attr_config(breakdowns: list[dict]) -> dict:
    return {
        "project_ids": [PROJECT_ID],
        "organization_id": ORG_ID,
        "workspace_id": WORKSPACE_ID,
        "granularity": "day",
        "time_range": {
            "preset": "custom",
            "custom_start": "2026-04-01T00:00:00Z",
            "custom_end": "2026-04-02T00:00:00Z",
        },
        "metrics": [
            {
                "id": "m_custom",
                "name": "latency_ms",
                "type": "custom_attribute",
                "attribute_key": "customer.score",
                "attribute_type": "number",
                "aggregation": "avg",
            }
        ],
        "breakdowns": breakdowns,
        "filters": [],
    }


def test_custom_attribute_single_and_empty_breakdowns():
    empty_builder = DashboardQueryBuilderV2(_custom_attr_config([]))
    sql_empty, _ = empty_builder.build_metric_query(empty_builder.metrics[0])
    assert "breakdown_value" not in sql_empty
    assert (
        empty_builder._breakdown_slots_for_metric(
            empty_builder.metric_info(empty_builder.metrics[0])
        )
        == []
    )

    single_builder = DashboardQueryBuilderV2(
        _custom_attr_config([{"type": "system_metric", "name": "model"}])
    )
    sql_single, _ = single_builder.build_metric_query(single_builder.metrics[0])
    assert "AS breakdown_value" in sql_single
    assert "concat(" not in sql_single
    assert "GROUP BY time_bucket, breakdown_value" in sql_single
    assert "ORDER BY time_bucket, breakdown_value" in sql_single
    single_slots = single_builder._breakdown_slots_for_metric(
        single_builder.metric_info(single_builder.metrics[0])
    )
    assert len(single_slots) == 1


def test_custom_attribute_two_field_breakdown_joins_both_dimensions():
    builder = DashboardQueryBuilderV2(
        _custom_attr_config(
            [
                {"type": "system_metric", "name": "model"},
                {
                    "type": "custom_attribute",
                    "name": "customer.region",
                    "attribute_type": "string",
                },
            ]
        )
    )
    metric = builder.metrics[0]
    sql, params = builder.build_metric_query(metric)

    assert "concat(toString(" in sql
    expected_tail = (
        ", ' / ', toString(attrs_string[%(_custom_bd_key_0)s])) AS breakdown_value"
    )
    assert expected_tail in sql
    assert "GROUP BY time_bucket, breakdown_value" in sql
    assert "ORDER BY time_bucket, breakdown_value" in sql
    assert params["custom_metric_attr_key"] == "customer.score"
    assert params["_custom_bd_key_0"] == "customer.region"
    assert "mapContains(attrs_string, %(_custom_bd_key_0)s)" in sql

    slots = builder._breakdown_slots_for_metric(builder.metric_info(metric))
    assert len(slots) == 2
    assert slots[1] == ("custom_attribute", "customer.region")


def test_custom_attribute_two_custom_breakdowns_preserve_both_params():
    builder = DashboardQueryBuilderV2(
        _custom_attr_config(
            [
                {
                    "type": "custom_attribute",
                    "name": "customer.tier",
                    "attribute_type": "string",
                },
                {
                    "type": "custom_attribute",
                    "name": "customer.region",
                    "attribute_type": "string",
                },
            ]
        )
    )
    sql, params = builder.build_metric_query(builder.metrics[0])

    assert (
        "concat(toString(attrs_string[%(_custom_bd_key_0)s]), ' / ', "
        "toString(attrs_string[%(_custom_bd_key_1)s])) AS breakdown_value"
    ) in sql
    assert params["_custom_bd_key_0"] == "customer.tier"
    assert params["_custom_bd_key_1"] == "customer.region"


def test_custom_attribute_multi_breakdown_gates_second_slot_urls(monkeypatch):
    _stub_recording_visibility(monkeypatch)
    store = _standard_store()
    builder = DashboardQueryBuilderV2(
        _custom_attr_config(
            [
                {"type": "system_metric", "name": "model"},
                {
                    "type": "custom_attribute",
                    "name": "recording_url",
                    "attribute_type": "string",
                },
            ]
        )
    )
    metric = builder.metrics[0]
    metric_info = {
        **builder.metric_info(metric),
        "query_complete": True,
        "query_status": "complete",
        "query_sampled": False,
    }
    bucket = datetime(2026, 4, 1, tzinfo=UTC)
    rows = [
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_WITHHELD}",
            "value": 12.0,
        },
        {
            "time_bucket": bucket,
            "breakdown_value": f"gpt-4o / {RECORDING_URL_KEPT}",
            "value": 8.0,
        },
    ]

    formatted = builder.format_results(
        [(metric_info, rows)],
        organization=SimpleNamespace(id=ORG_ID),
        trace_execute=store,
    )
    assert [s["name"] for s in formatted["metrics"][0]["series"]] == [
        "gpt-4o / [link not shown 1]",
        f"gpt-4o / {RECORDING_URL_KEPT}",
    ]
    assert formatted["metrics"][0]["query_complete"] is True
