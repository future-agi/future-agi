"""Unit tests for structured CHOICE/CHOICES eval breakdown labels in dashboards."""

import uuid

import pytest

from tracer.services.clickhouse.query_builders.dashboard import (
    DashboardQueryBuilder,
    DashboardQueryBuilderV2,
    eval_choice_label_expr,
)


def _base_config(metrics, breakdowns):
    return {
        "organization_id": str(uuid.uuid4()),
        "workspace_id": str(uuid.uuid4()),
        "time_range": {
            "start": "2026-08-01T00:00:00Z",
            "end": "2026-08-02T00:00:00Z",
        },
        "granularity": "hour",
        "metrics": metrics,
        "breakdowns": breakdowns,
        "filters": [],
    }


def test_eval_choice_label_expr_extracts_structured_choice_and_choices():
    expr = eval_choice_label_expr("e.eval_output_str")
    assert "JSONType(e.eval_output_str, 'choice') = 'String'" in expr
    assert "JSONExtractString(e.eval_output_str, 'choice')" in expr
    assert "JSONType(e.eval_output_str, 'choices') = 'Array'" in expr
    assert "JSONExtractArrayRaw(e.eval_output_str, 'choices')" in expr
    assert "JSONType(e.eval_output_str) = 'Array'" in expr
    assert "JSONHas(e.eval_output_str, 'choice')" in expr
    assert "empty(e.eval_output_str), '(not set)', e.eval_output_str)" in expr


@pytest.mark.parametrize("output_type", ["CHOICE", "CHOICES"])
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
def test_same_eval_choice_breakdown_uses_choice_label_expr(builder_cls, output_type):
    eval_id = str(uuid.uuid4())
    metric = {
        "type": "eval_metric",
        "name": eval_id,
        "output_type": output_type,
        "aggregation": "count",
    }
    config = _base_config([metric], breakdowns=[dict(metric)])

    sql, _, _ = builder_cls(config).build_all_queries()[0]

    assert f"{eval_choice_label_expr('e.eval_output_str')} AS breakdown_value" in sql


@pytest.mark.parametrize("output_type", ["CHOICE", "CHOICES"])
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
def test_companion_eval_choice_breakdown_uses_choice_label_expr(
    builder_cls, output_type
):
    metric = {
        "type": "eval_metric",
        "name": str(uuid.uuid4()),
        "output_type": "SCORE",
        "aggregation": "count",
    }
    breakdown = {
        "type": "eval_metric",
        "name": str(uuid.uuid4()),
        "output_type": output_type,
    }
    config = _base_config([metric], breakdowns=[breakdown])

    sql, _, _ = builder_cls(config).build_all_queries()[0]
    expected_label = eval_choice_label_expr("ev_bd0.eval_output_str")

    assert (
        "if(ifNull(ev_bd0.eval_matched, 0) = 0 OR ev_bd0.eval_output_str = '', "
        f"'(not set)', {expected_label})" in sql
    )


@pytest.mark.parametrize("output_type", ["CHOICE", "CHOICES"])
@pytest.mark.parametrize(
    "builder_cls", [DashboardQueryBuilder, DashboardQueryBuilderV2]
)
def test_span_eval_choice_breakdown_uses_choice_label_expr(builder_cls, output_type):
    eval_id = str(uuid.uuid4())
    metric = {
        "type": "system_metric",
        "name": "trace_count",
        "aggregation": "count",
    }
    breakdown = {
        "type": "eval_metric",
        "name": "structured_choice_eval",
        "config_id": eval_id,
        "output_type": output_type,
    }
    config = _base_config([metric], breakdowns=[breakdown])

    bd_info = builder_cls(config)._resolve_all_breakdowns({})[0]
    expected_label = eval_choice_label_expr("ev0.eval_output_str")

    assert (
        bd_info["expr"]
        == f"if(ifNull(ev0.eval_matched, 0) = 0, '(not set)', {expected_label})"
    )
