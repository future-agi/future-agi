"""TrajectDB-native dashboard queries retain project scope in every metric path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.trajectdb.query_builders.dashboard import (
    DashboardQueryBuilder,
    InvalidMetricCombinationError,
)

ORG = "22222222-2222-4222-8222-222222222222"
PROJECT_A = "11111111-1111-4111-8111-111111111111"
PROJECT_B = "99999999-9999-4999-8999-999999999999"
LABEL_A = "44444444-4444-4444-8444-444444444444"
TEMPLATE_MAIN = "33333333-3333-4333-8333-333333333333"


def _config(metric, *, project_ids=None, filters=None, breakdowns=None):
    start = datetime(2026, 10, 22, 12, tzinfo=UTC)
    return {
        "organization_id": ORG,
        "project_ids": project_ids or [PROJECT_A, PROJECT_B],
        "granularity": "day",
        "time_range": {
            "custom_start": start.isoformat(),
            "custom_end": (start + timedelta(hours=1)).isoformat(),
        },
        "metrics": [metric],
        "filters": filters or [],
        "breakdowns": breakdowns or [],
    }


def _build(metric, **kwargs):
    builder = DashboardQueryBuilder(_config(metric, **kwargs))
    return builder.build_metric_query(metric)


@pytest.mark.unit
def test_system_metric_query_contains_all_project_scope_parameters():
    sql, params = _build({"id": "latency", "type": "system_metric", "aggregation": "avg"})
    assert "project_id IN {project_ids:Array(String)}" in sql
    assert params["project_ids"] == (PROJECT_A, PROJECT_B)
    assert "is_deleted = 0" in sql


@pytest.mark.unit
def test_single_project_query_uses_exact_project_predicate():
    sql, params = _build(
        {"id": "span_count", "type": "system_metric", "aggregation": "count"},
        project_ids=[PROJECT_A],
    )
    assert "project_id = {project_id:String}" in sql
    assert params["project_id"] == PROJECT_A
    assert "project_ids" not in params


@pytest.mark.unit
def test_custom_attribute_filter_is_bound_and_remains_project_scoped():
    metric = {
        "id": "quality",
        "type": "custom_attribute",
        "attribute_key": "quality.score",
        "aggregation": "avg",
    }
    sql, params = _build(metric)
    assert "attributes[{metric_key:String}]" in sql
    assert params["metric_key"] == "quality.score"
    assert "project_ids" in params


@pytest.mark.unit
def test_annotation_metric_binds_label_and_project_scope():
    metric = {
        "id": LABEL_A,
        "label_id": LABEL_A,
        "type": "annotation_metric",
        "aggregation": "sum",
    }
    sql, params = _build(metric)
    assert "pg_model_hub_score" in sql
    assert params["label_id"] == LABEL_A
    assert "tracer_project_id IN {project_ids:Array(String)}" in sql


@pytest.mark.unit
def test_eval_metric_binds_config_and_project_scope():
    metric = {
        "id": TEMPLATE_MAIN,
        "config_id": TEMPLATE_MAIN,
        "type": "eval_metric",
        "output_type": "SCORE",
        "aggregation": "count",
    }
    sql, params = _build(metric)
    assert "pg_tracer_eval_logger" in sql
    assert params["config_id"] == TEMPLATE_MAIN
    assert "project_id IN {project_ids:Array(String)}" in sql


@pytest.mark.unit
def test_unknown_metric_is_refused_instead_of_returning_unscoped_sql():
    with pytest.raises(ValueError, match="unknown dashboard metric"):
        _build({"id": "not_a_metric", "type": "system_metric"})


@pytest.mark.unit
def test_eval_breakdown_is_refused():
    metric = {
        "id": TEMPLATE_MAIN,
        "config_id": TEMPLATE_MAIN,
        "type": "eval_metric",
        "output_type": "SCORE",
        "breakdowns": [{"name": "project"}],
    }
    with pytest.raises(InvalidMetricCombinationError):
        _build(metric)


@pytest.mark.unit
def test_attribute_breakdown_requires_a_key():
    metric = {"id": "span_count", "type": "system_metric", "aggregation": "count"}
    with pytest.raises(ValueError, match="attribute breakdown needs a key"):
        _build(metric, breakdowns=[{"name": "attribute"}])
