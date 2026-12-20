"""Unit tests for saved_tags overlay in DashboardQueryBuilderV2."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)


def _dashboard_config(
    *,
    breakdowns: list[dict] | None = None,
    filters: list[dict] | None = None,
    metrics: list[dict] | None = None,
) -> dict:
    end = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    start = end - timedelta(days=7)
    return {
        "workflow": "observability",
        "project_ids": [str(uuid4())],
        "organization_id": str(uuid4()),
        "workspace_id": str(uuid4()),
        "start_date": start,
        "end_date": end,
        "granularity": "day",
        "metrics": metrics
        or [
            {
                "name": "span_count",
                "type": "system_metric",
                "aggregation": "count",
            }
        ],
        "breakdowns": breakdowns or [],
        "filters": filters or [],
    }


def _tag_breakdown() -> dict:
    return {"type": "system_metric", "name": "tag"}


def _tag_filter(value: str = "prod") -> dict:
    return {
        "source": "traces",
        "metric_type": "system_metric",
        "metric_name": "tag",
        "operator": "equal_to",
        "value": value,
    }


def test_dashboard_tag_breakdown_skips_saved_tags_when_flag_off():
    config = _dashboard_config(breakdowns=[_tag_breakdown()])
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=False,
    ):
        sql, _params, _metric = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "saved_tags" not in sql
    assert "sv_span" not in sql
    assert "sv_trace" not in sql
    assert "arrayJoin(JSONExtract(tags, 'Array(String)'))" in sql


def test_dashboard_non_tag_query_skips_saved_tags_even_when_flag_on():
    config = _dashboard_config(breakdowns=[{"type": "system_metric", "name": "model"}])
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        sql, _params, _metric = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "saved_tags" not in sql
    assert "sv_span" not in sql
    assert "sv_trace" not in sql


def test_dashboard_tag_breakdown_overlays_saved_span_and_trace_tags():
    config = _dashboard_config(breakdowns=[_tag_breakdown()])
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        sql, _params, _metric = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "FROM saved_tags" in sql
    assert "entity_type = 'span'" in sql
    assert "entity_type = 'trace'" in sql
    assert "HAVING latest_is_deleted = 0" in sql
    assert "LEFT ANY JOIN" in sql
    assert "AS sv_span" in sql
    assert "AS sv_trace" in sql
    assert "JSONExtractString(tag_item, 'name')" in sql
    assert "arrayDistinct(" in sql
    assert "AS tags" in sql
    assert "arrayJoin(JSONExtract(tags, 'Array(String)'))" in sql


def test_dashboard_tag_filter_overlays_saved_tags_and_preserves_filter_param():
    config = _dashboard_config(filters=[_tag_filter("vip")])
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        sql, params, _metric = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "FROM saved_tags" in sql
    assert "entity_type = 'span'" in sql
    assert "entity_type = 'trace'" in sql
    assert "arrayJoin(JSONExtract(tags, 'Array(String)')) =" in sql
    assert "vip" in params.values()


def test_dashboard_tag_query_in_latest_state_mode_wraps_finalized_source():
    config = _dashboard_config(
        breakdowns=[_tag_breakdown()],
        filters=[_tag_filter("prod")],
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        builder = DashboardQueryBuilderV2(config)
        builder._latest_state_spans_required = True
        sql, _params, _metric = builder.build_all_queries()[0]

    assert "FROM spans AS finalized FINAL" in sql
    assert "FROM saved_tags" in sql
    assert "dashboard_filter_candidate_identities" not in sql


def test_dashboard_builder_probes_saved_tags_joinable_once_per_instance():
    config = _dashboard_config(
        breakdowns=[_tag_breakdown()],
        metrics=[
            {"name": "span_count", "type": "system_metric", "aggregation": "count"},
            {"name": "cost", "type": "system_metric", "aggregation": "sum"},
        ],
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ) as probe:
        queries = DashboardQueryBuilderV2(config).build_all_queries()

    assert len(queries) == 2
    assert all("FROM saved_tags" in sql for sql, _, _ in queries)
    probe.assert_called_once()


def test_dashboard_raw_tag_query_wraps_bare_spans_prewhere_before_joins():
    config = _dashboard_config(breakdowns=[_tag_breakdown()])
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        sql, _params, _metric = DashboardQueryBuilderV2(config).build_all_queries()[0]

    assert "FROM spans\n" in sql
    assert ") AS base_sp\n" in sql
    assert "spans AS base_sp\n" not in sql


def test_dashboard_eval_metric_tag_breakdown_and_filter_overlay_saved_tags():
    eval_template_id = str(uuid4())
    metric = {
        "name": eval_template_id,
        "type": "eval_metric",
        "config_id": eval_template_id,
        "output_type": "SCORE",
        "aggregation": "avg",
    }
    for kwargs in (
        {"breakdowns": [_tag_breakdown()]},
        {"filters": [_tag_filter("vip")]},
    ):
        config = _dashboard_config(metrics=[metric], **kwargs)
        with patch(
            "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
            return_value=True,
        ):
            sql, _params, _meta = DashboardQueryBuilderV2(config).build_all_queries()[0]

        assert "FROM saved_tags" in sql
        assert "AS sv_span" in sql
        assert "AS sv_trace" in sql


def test_dashboard_latest_state_tag_and_user_dimension_overlays_saved_tags():
    config = _dashboard_config(
        breakdowns=[_tag_breakdown(), {"type": "system_metric", "name": "user"}],
        filters=[_tag_filter("prod")],
    )
    with patch(
        "tracer.services.clickhouse.v2.query_builders.dashboard.saved_tags_joinable",
        return_value=True,
    ):
        builder = DashboardQueryBuilderV2(config)
        builder._latest_state_spans_required = True
        sql, _params, _metric = builder.build_all_queries()[0]

    assert "FROM saved_tags" in sql
    assert "AS sv_span" in sql
    assert "AS sv_trace" in sql
    assert "end_users" in sql
