"""Numeric breakdown labels agree with grouped labels without rounding values."""

from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)

pytestmark = pytest.mark.unit


@pytest.fixture
def builder():
    return DashboardQueryBuilder(
        {
            "project_ids": ["00000000-0000-4000-8000-000000000001"],
            "granularity": "day",
            "time_range": {
                "custom_start": "2026-09-10T00:00:00+00:00",
                "custom_end": "2026-09-11T00:00:00+00:00",
            },
            "metrics": [{"id": "latency", "name": "latency", "aggregation": "avg"}],
            "breakdowns": [
                {
                    "name": "amount",
                    "type": "custom_attribute",
                    "attribute_type": "number",
                }
            ],
        }
    )


@pytest.mark.parametrize("with_period_aggregate", [False, True])
@pytest.mark.parametrize(
    "breakdown_value, expected_name",
    [
        # Numeric custom breakdowns now arrive as ClickHouse strings, not floats.
        ("10", "10"),
        ("10.5", "10.5"),
        ("0", "0"),
        ("-10", "-10"),
        ("1.0000000000000002", "1.0000000000000002"),
        ("1.2345678901234567", "1.2345678901234567"),
        ("9007199254740992", "9007199254740992"),
        (9007199254740993, "9007199254740993"),
        (True, "True"),
        (False, "False"),
        ("10.0", "10.0"),
        ("10.5", "10.5"),
        ("customer", "customer"),
        (float("inf"), "inf"),
        (float("nan"), "nan"),
    ],
)
def test_ungrouped_breakdown_label_preserves_value(
    builder, breakdown_value, expected_name, with_period_aggregate
):
    rows = [
        {
            "time_bucket": datetime(2026, 9, 10, tzinfo=UTC),
            "breakdown_value": breakdown_value,
            "value": 12.5,
        }
    ]
    if with_period_aggregate:
        rows.append(
            {
                "breakdown_value": breakdown_value,
                "is_period_aggregate": 1,
                "value": 12.5,
            }
        )

    result = builder.format_results([(builder.metrics[0], rows)])

    series = result["metrics"][0]["series"]
    assert [item["name"] for item in series] == [expected_name]
    assert series[0]["data"][0]["value"] == 12.5
    if with_period_aggregate:
        assert series[0]["aggregate_value"] == 12.5


@pytest.mark.parametrize("with_period_aggregate", [False, True])
@pytest.mark.parametrize(
    "breakdown_value, expected_name", [(10.0, "10.0"), (0.0, "0.0"), (10.5, "10.5")]
)
def test_numeric_system_breakdown_preserves_existing_labels(
    builder, breakdown_value, expected_name, with_period_aggregate
):
    builder.breakdowns = [{"type": "system_metric", "name": "cost"}]
    sql, _ = builder.build_metric_query(builder.metrics[0])
    assert "cost AS breakdown_value" in sql
    test_ungrouped_breakdown_label_preserves_value(
        builder, breakdown_value, expected_name, with_period_aggregate
    )


@pytest.mark.parametrize("label", ["10", "10.5", "10.0", "true"])
def test_grouped_breakdown_labels_are_already_formatted(builder, label):
    builder.group_by = {"type": "attribute", "key": "amount", "limit": 5}
    rows = [
        {
            "time_bucket": datetime(2026, 9, 10, tzinfo=UTC),
            "breakdown_value": f"value:{label}",
            "value": 12.5,
        }
    ]

    result = builder.format_results([(builder.metrics[0], rows)])

    assert [item["name"] for item in result["metrics"][0]["series"]] == [label]


@pytest.fixture(params=["legacy", "v2-raw", "v2-latest"])
def query_builder(request, builder, monkeypatch):
    cls = (
        DashboardQueryBuilder if request.param == "legacy" else DashboardQueryBuilderV2
    )
    result = cls(
        {
            **builder.config,
            "organization_id": "00000000-0000-4000-8000-000000000002",
            "workspace_id": "00000000-0000-4000-8000-000000000003",
        }
    )
    result._latest_state_spans_required = request.param == "v2-latest"
    # Identity resolution is PostgreSQL-backed; exercise SQL compilation, not ORM.
    monkeypatch.setattr(
        result, "_resolve_eval_template_identity", lambda *args: "eval-id"
    )
    return result


METRICS = [
    pytest.param({"id": "latency", "aggregation": "avg"}, id="system"),
    pytest.param(
        {
            "id": "measurement",
            "type": "custom_attribute",
            "attribute_key": "measurement",
            "attribute_type": "number",
            "aggregation": "avg",
        },
        id="custom",
    ),
    pytest.param(
        {
            "id": "quality",
            "name": "quality",
            "type": "eval_metric",
            "output_type": "SCORE",
            "aggregation": "avg",
        },
        id="eval",
    ),
]


def breakdown_expression(builder, metric, attribute_type):
    """Expected existing typed expression, before numeric label conversion."""
    if metric.get("type") == "eval_metric":
        if attribute_type == "number":
            return (
                "s."
                + (
                    "attrs_number"
                    if isinstance(builder, DashboardQueryBuilderV2)
                    else "span_attr_num"
                )
                + "[%(_ev_bd_attr_key_0)s]"
            )
        # Preserve the eval path's existing string/boolean expression verbatim.
        attr_map = (
            "attrs_string"
            if isinstance(builder, DashboardQueryBuilderV2)
            else "span_attr_str"
        )
        expr = f"s.{attr_map}[%(_ev_bd_attr_key_0)s]"
        return f"if({expr} != '', {expr}, '(not set)')"
    if (
        isinstance(builder, DashboardQueryBuilderV2)
        and builder._latest_state_spans_required
        and metric.get("type") == "custom_attribute"
        and not builder.group_by
    ):
        return "tupleElement(latest_metric_state, 6)"
    maps = (
        {"number": "attrs_number", "boolean": "attrs_bool", "string": "attrs_string"}
        if isinstance(builder, DashboardQueryBuilderV2)
        else {
            "number": "span_attr_num",
            "boolean": "span_attr_bool",
            "string": "span_attr_str",
        }
    )
    return f"{maps[attribute_type]}[%(_custom_bd_key_0)s]"


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("with_period_aggregate", [False, True])
def test_numeric_breakdown_sql_returns_clickhouse_string(
    query_builder, metric, with_period_aggregate
):
    query_builder.include_period_aggregate = with_period_aggregate
    sql, params = query_builder.build_metric_query(metric)
    expr = breakdown_expression(query_builder, metric, "number")
    if metric.get("type") == "eval_metric":
        # Preserve the missing-key bucket without treating numeric zero as absent.
        attr_map = expr.split("[")[0]
        expected = (
            f"if(mapContains({attr_map}, %(_ev_bd_attr_key_0)s), "
            f"toString({expr}), '(not set)') AS breakdown_value"
        )
        assert params["_ev_bd_attr_key_0"] == "amount"
    else:
        expected = f"toString({expr}) AS breakdown_value"
        assert params["_custom_bd_key_0"] == "amount"
    assert expected in sql
    grouping = (
        "GROUP BY GROUPING SETS" if with_period_aggregate else "GROUP BY time_bucket"
    )
    assert grouping in sql


@pytest.mark.parametrize("metric", METRICS)
@pytest.mark.parametrize("attribute_type", ["boolean", "string"])
def test_nonnumeric_breakdown_sql_is_unchanged(query_builder, metric, attribute_type):
    query_builder.breakdowns = [
        {
            "name": "amount",
            "type": "custom_attribute",
            "attribute_type": attribute_type,
        }
    ]
    sql, _ = query_builder.build_metric_query(metric)
    expr = breakdown_expression(query_builder, metric, attribute_type)
    assert f"{expr} AS breakdown_value" in sql
    assert f"toString({expr}) AS breakdown_value" not in sql


@pytest.mark.parametrize("metric", METRICS[:2])
@pytest.mark.parametrize("with_period_aggregate", [False, True])
@pytest.mark.parametrize(
    "numeric_value, wire_label",
    [
        (10.0, "10"),
        (10.5, "10.5"),
        (-3.0, "-3"),
        (1e-7, "1e-7"),
        (1.5e20, "1.5e20"),
        (123456789012.0, "123456789012"),
    ],
)
def test_grouped_and_ungrouped_numeric_names_match(
    query_builder, metric, with_period_aggregate, numeric_value, wire_label
):
    # These are wire fixtures, not a Python reimplementation of ClickHouse float
    # formatting. SQL must delegate conversion, then the response must preserve it.
    assert float(wire_label) == numeric_value
    query_builder.include_period_aggregate = with_period_aggregate
    ungrouped_sql, _ = query_builder.build_metric_query(metric)
    expr = breakdown_expression(query_builder, metric, "number")
    assert f"toString({expr}) AS breakdown_value" in ungrouped_sql
    names = []
    for grouped in (False, True):
        query_builder.group_by = (
            {"type": "attribute", "key": "amount", "limit": 5} if grouped else None
        )
        if grouped:
            sql, params = query_builder.build_metric_query(metric)
            expr = breakdown_expression(query_builder, metric, "number")
            assert f"toString({expr}) AS group_dimension" in sql
            assert "toString(toString(" not in sql
            assert "ORDER BY count() DESC, group_dimension ASC" in sql
            assert params["group_by_limit"] == 5
        label = f"value:{wire_label}" if grouped else wire_label
        rows = [
            {
                "time_bucket": datetime(2026, 9, 10, tzinfo=UTC),
                "breakdown_value": label,
                "value": 12.5,
            }
        ]
        if with_period_aggregate:
            rows.append(
                {"breakdown_value": label, "is_period_aggregate": 1, "value": 42.5}
            )
        series = query_builder.format_results([(metric, rows)])["metrics"][0]["series"]
        assert len(series) == 1
        assert series[0]["data"][0]["value"] == 12.5
        if with_period_aggregate:
            assert series[0]["aggregate_value"] == 42.5
        names.append(series[0]["name"])
    assert names == [wire_label, wire_label]


@pytest.mark.parametrize("metric", METRICS)
def test_numeric_wire_label_is_not_reformatted(query_builder, metric):
    rows = [
        {
            "time_bucket": datetime(2026, 9, 10, tzinfo=UTC),
            "breakdown_value": label,
            "value": 12.5,
        }
        for label in ("1e-7", "1.5e20", "123456789012", "10.0")
    ]
    series = query_builder.format_results([(metric, rows)])["metrics"][0]["series"]
    assert {item["name"] for item in series} == {row["breakdown_value"] for row in rows}
