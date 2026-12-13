"""Regression tests for Observe Output/Input filters, Env/Release, Delete route, and cost_status."""

import inspect
import uuid

import pytest
from django.urls import resolve, reverse

from tracer.services import dashboard_metrics_catalog
from tracer.services.clickhouse.query_builders.dashboard import (
    SYSTEM_METRICS,
    DashboardQueryBuilder,
)
from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    compile_span_filter_plans,
    compile_trace_filter_plans,
)
from tracer.services.clickhouse.v2.query_builders.filters import (
    ClickHouseFilterBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.observe_usage import (
    ObserveTraceListQueryBuilderV2,
)
from tracer.services.clickhouse.v2.query_builders.trace_list import (
    apply_trace_rollup,
)
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.utils.otel import calculate_cost
from tracer.views.trace_delete import ProjectTraceDeleteView

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True, scope="session")
def _drop_legacy_ch_spans_mvs():
    yield


@pytest.fixture(autouse=True, scope="session")
def _ensure_test_score_tenant_column():
    yield


def test_output_filter_routes_to_spans_column_in_bounded_trace_and_span_plans():
    output_filter = [
        {
            "column_id": "output",
            "filter_config": {
                "col_type": "SYSTEM_METRIC",
                "filter_type": "text",
                "filter_op": "in",
                "filter_value": ["lighthouse-birch"],
            },
        }
    ]
    trace_plans = compile_trace_filter_plans(
        output_filter, filter_builder_cls=ClickHouseFilterBuilderV2
    )
    assert len(trace_plans) == 1
    assert "JSONExtractString(output)" in trace_plans[0].seed_predicate
    assert "startsWith(output, '\"')" in trace_plans[0].seed_predicate
    assert "span_attr_str" not in trace_plans[0].seed_predicate

    span_plans = compile_span_filter_plans(output_filter)
    assert len(span_plans) == 1
    assert "JSONExtractString(output)" in span_plans[0].seed_predicate

    # ObserveTraceListQueryBuilderV2 supports bounded scan + sorted list with output filter
    builder = ObserveTraceListQueryBuilderV2(
        project_id=str(uuid.uuid4()),
        filters=output_filter,
        page_number=0,
        page_size=25,
    )
    assert builder.supports_bounded_filter_scan() is True
    sql, params = builder.build_usage_sorted_query(
        [{"column_id": "cost", "sort_order": "desc"}]
    )
    assert "JSONExtractString(output)" in sql
    assert "is_io_match" in sql
    assert "lighthouse-birch" in str(params.values())


def test_filters_py_io_expr_quoting_is_valid():
    fb = ClickHouseFilterBuilderV2(
        table="spans", query_mode=ClickHouseFilterBuilderV2.QUERY_MODE_SPAN
    )
    sql, _ = fb.translate(
        [
            {
                "column_id": "output",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "lighthouse-birch",
                },
            }
        ]
    )
    assert "startsWith(output, '\"')" in sql
    assert "endsWith(output, '\"')" in sql
    assert "JSONExtractString(output)" in sql

    null_sql, _ = fb.translate(
        [
            {
                "column_id": "output",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "is_null",
                    "filter_value": None,
                },
            }
        ]
    )
    assert "output = " in null_sql


def test_environment_and_release_wired_across_catalog_dashboard_v1_and_public_query():
    # v1 SYSTEM_METRIC_MAP
    assert ClickHouseFilterBuilder.SYSTEM_METRIC_MAP["environment"] == "environment"
    assert ClickHouseFilterBuilder.SYSTEM_METRIC_MAP["release"] == "release"

    # Dashboard maps
    assert "environment" in SYSTEM_METRICS
    assert "release" in SYSTEM_METRICS
    assert "environment" in DashboardQueryBuilder._BREAKDOWN_COL_MAP
    assert "release" in DashboardQueryBuilder._BREAKDOWN_COL_MAP
    assert "environment" in DashboardQueryBuilder._STRING_FILTER_COL
    assert "release" in DashboardQueryBuilder._STRING_FILTER_COL

    # Public query uses fallback expression instead of bare column
    assert (
        "deployment.environment" in PublicObserveQueryBuilder._GROUP_SQL["environment"]
    )
    assert "service.version" in PublicObserveQueryBuilder._GROUP_SQL["release"]
    assert (
        "resource_attrs.`environment`"
        in PublicObserveQueryBuilder._GROUP_SQL["environment"]
    )

    # Bounded filter scan plans use fallback expression
    env_plans = compile_trace_filter_plans(
        [
            {
                "column_id": "environment",
                "filter_config": {
                    "col_type": "SYSTEM_METRIC",
                    "filter_type": "text",
                    "filter_op": "equals",
                    "filter_value": "prod",
                },
            }
        ],
        filter_builder_cls=ClickHouseFilterBuilderV2,
    )
    assert "deployment.environment" in env_plans[0].seed_predicate

    # Dashboard metrics catalog defines built-in Environment and Release entries
    src = inspect.getsource(dashboard_metrics_catalog)
    assert '"name": "environment"' in src
    assert '"name": "release"' in src


def test_project_trace_delete_url_resolves_to_view():
    pid = uuid.uuid4()
    url = reverse("project-trace-delete", kwargs={"project_id": pid})
    assert url.endswith(f"/project/{pid}/traces/delete/")
    match = resolve(url)
    assert match.func.view_class is ProjectTraceDeleteView


def test_cost_kind_and_rollup_status_distinguish_explicit_zero_from_unknown():
    # Explicit $0.00 on plain OTel span (no fi.normalization.profile) -> NOT unknown
    attrs_free = {"gen_ai.cost.total": 0.0}
    cost_free = calculate_cost(
        attributes=attrs_free,
        prompt_tokens=100,
        completion_tokens=21,
        model="unlisted-custom-model-xyz",
        organization_id=None,
        project_type="",
        workspace=None,
    )
    assert cost_free == 0.0
    assert attrs_free.get("fi.cost.kind") != "unknown"

    # Unlisted model with tokens and no explicit cost -> unknown
    attrs_unknown = {}
    cost_unk = calculate_cost(
        attributes=attrs_unknown,
        prompt_tokens=100,
        completion_tokens=21,
        model="unlisted-custom-model-xyz",
        organization_id=None,
        project_type="",
        workspace=None,
    )
    assert cost_unk == 0
    assert attrs_unknown["fi.cost.kind"] == "unknown"

    # Rollup with unknown cost only -> cost=None, cost_status="unknown", price_known=False
    row_unk = {"cost": 0.0}
    apply_trace_rollup(
        row_unk,
        {
            "trace_rollup_present": True,
            "trace_rollup_cost": 0.0,
            "trace_rollup_cost_unknown": True,
        },
    )
    assert row_unk["cost"] is None
    assert row_unk["cost_status"] == "unknown"
    assert row_unk["price_known"] is False

    # Rollup with mixed priced + unpriced spans -> cost_status="partial", price_known=False
    row_partial = {"cost": 0.0}
    apply_trace_rollup(
        row_partial,
        {
            "trace_rollup_present": True,
            "trace_rollup_cost": 0.037,
            "trace_rollup_cost_unknown": True,
        },
    )
    assert row_partial["cost"] == 0.037
    assert row_partial["cost_status"] == "partial"
    assert row_partial["price_known"] is False

    # Rollup with explicit $0.00 known free -> cost=0.0, cost_status="known", price_known=True
    row_free = {"cost": 0.0}
    apply_trace_rollup(
        row_free,
        {
            "trace_rollup_present": True,
            "trace_rollup_cost": 0.0,
            "trace_rollup_cost_unknown": False,
        },
    )
    assert row_free["cost"] == 0.0
    assert row_free["cost_status"] == "known"
    assert row_free["price_known"] is True
