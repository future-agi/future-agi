"""Custom span metrics: only a row count is weighted and labeled estimated.

Unweighted aggregates (avg, sum, percentiles) keep their narrow reads: they do
not read the sampling Maps and report estimated = 0 (lens #3820 P2-3).
Offline SQL/projection contracts and scalar-expression evaluation, not live
ClickHouse execution. Exercise the compact latest-state source separately:
a weighted winner tuple must carry the probability through every projection
boundary; an unweighted one must not carry it at all.
"""

import re
from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
    _split_select_expressions,
)
from tracer.tests.test_dashboard_sampling_sql import (
    config,
    expression,
    metric,
    scalar_result,
)

pytestmark = pytest.mark.unit
START = datetime(2026, 9, 9, tzinfo=UTC)


def custom_metric(aggregation="avg"):
    return metric(
        "quality",
        aggregation,
        type="custom_attribute",
        attribute_key="quality",
        attribute_type="number",
    )


def custom_config(*, shape="ordinary", filtered=False):
    query = config([custom_metric()])
    if shape != "ordinary":
        query["breakdowns"] = [
            {
                "name": "customer.tier",
                "type": "custom_attribute",
                "attribute_type": "string",
            }
        ]
    if shape == "grouped":
        query["group_by"] = {"type": "attribute", "key": "customer.tier", "limit": 2}
    if filtered:
        query["filters"] = [
            {
                "metric_type": "custom_attribute",
                "source": "traces",
                "canonical_filter": {
                    "column_id": "customer.region",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "in",
                        "filter_value": ["west"],
                        "attribute_value_types": ["string"],
                    },
                },
            }
        ]
    return query


def assert_sampled_average(
    builder, sql, estimated_expression, ratio, expected, *, period
):
    # Replace only the source column, then evaluate the emitted aggregate.
    # Different probabilities would not change this ordinary sample average.
    value = expression(sql, "value")
    assert re.fullmatch(
        r"avg\((?:group_metric_value|metric_value|"
        r"(?:span_attr_num|attrs_number)\[%\(custom_metric_attr_key\)s\])\)",
        value,
    )
    assert "sampling" not in value
    observations = [(2, ratio), (6, ratio)]
    average = scalar_result(re.sub(r"(?<=avg\().*(?=\)$)", "cost", value), observations)
    estimated = scalar_result(estimated_expression, observations)
    assert average == 4
    assert estimated == expected
    rows = [{"time_bucket": START, "value": average, "estimated": estimated}]
    if builder.breakdowns:
        rows[0]["breakdown_value"] = "value:gold" if builder.group_by else "gold"
    if period:
        assert "GROUPING SETS" in sql
        assert "is_period_aggregate" in sql
        rows.append({**rows[0], "is_period_aggregate": 1})
    result = builder.format_results([(builder.metric_info(builder.metrics[0]), rows)])
    assert result["estimated"] is bool(expected)
    output = result["metrics"][0]
    assert output["estimated"] is bool(expected)
    assert output["series"][0]["data"][0]["value"] == 4
    if period:
        assert output["series"][0]["aggregate_value"] == 4


@pytest.mark.parametrize(
    "builder_type", [DashboardQueryBuilder, DashboardQueryBuilderV2], ids=["v1", "v2"]
)
@pytest.mark.parametrize("shape", ["ordinary", "breakdown", "grouped"])
@pytest.mark.parametrize("period", [False, True])
@pytest.mark.parametrize("ratio,expected", [(0.25, 1), (None, 0), (2, 0)])
def test_custom_average_is_neither_weighted_nor_labeled(
    builder_type, shape, period, ratio, expected
):
    builder = builder_type(custom_config(shape=shape))
    builder.include_period_aggregate = period
    sql, params = builder.build_metric_query(builder.metrics[0])
    estimated = expression(sql, "estimated")
    assert params["custom_metric_attr_key"] == "quality"
    assert "mapContains(" in sql
    if shape == "grouped":
        assert "group_sampling_ratio" not in sql, (
            "Unweighted group rows carry no probability"
        )
        assert expression(sql, "value") == "avg(group_metric_value)"
    else:
        attr_map = (
            "attrs_number"
            if builder_type is DashboardQueryBuilderV2
            else "span_attr_num"
        )
        assert (
            expression(sql, "value") == f"avg({attr_map}[%(custom_metric_attr_key)s])"
        )
    # Changed in lens #3820 P2-3: an average no longer reads the sampling Maps,
    # so it is exact-labeled whatever the input probability.
    assert "fi.sampling.ratio" not in sql
    assert estimated == "0"
    assert_sampled_average(builder, sql, estimated, ratio, 0, period=period)


@pytest.mark.parametrize("breakdown", [False, True])
@pytest.mark.parametrize("filtered", [False, True])
@pytest.mark.parametrize("period", [False, True])
@pytest.mark.parametrize("ratio,expected", [(0.25, 1), (None, 0), (2, 0)])
@pytest.mark.parametrize("aggregation", ["count", "avg"])
def test_v2_latest_custom_projection_carries_winner_probability(
    breakdown, filtered, period, ratio, expected, aggregation
):
    query = custom_config(
        shape="breakdown" if breakdown else "ordinary", filtered=filtered
    )
    query["metrics"] = [custom_metric(aggregation)]
    builder = DashboardQueryBuilderV2(query)
    builder.include_period_aggregate = period
    sql, _ = builder._build_metric_query_for_snapshot_mode(
        builder.metrics[0], latest_state=True
    )
    estimated = expression(sql, "estimated")
    winner = re.search(r"tuple\((.*?)\) AS metric_winner", sql, re.S)
    assert winner is not None
    fields = _split_select_expressions(winner.group(1))
    if aggregation == "avg":
        # Changed in lens #3820 P2-3: unweighted winners carry no probability.
        assert expression(sql, "value") == "avg(metric_value)"
        assert estimated == "0"
        assert "fi.sampling.ratio" not in sql
        assert len(fields) == 4 + 2 * breakdown + filtered
        assert "metric_sampling_ratio" not in sql
        assert_sampled_average(builder, sql, estimated, ratio, 0, period=period)
        return
    assert expression(sql, "value") == "sum(1.0 / metric_sampling_ratio)"
    assert estimated == "max(metric_sampling_ratio < 1)"
    probability = fields[-1]
    assert "custom_metric_source.attrs_number['fi.sampling.ratio']" in probability
    assert len(fields) == 5 + 2 * breakdown + filtered
    assert (
        f"tupleElement(latest_metric_state, {len(fields)}) AS metric_sampling_ratio"
        in sql
    )
    assert re.search(
        r"SELECT start_time, metric_value, metric_sampling_ratio(?:, breakdown_value)?\s+FROM live_custom_metric_spans",
        sql,
    )
    assert "FROM spans AS custom_metric_source FINAL" in sql
    assert "tupleElement(latest_metric_state, 3) = 1" in sql
    if breakdown:
        assert "tupleElement(latest_metric_state, 5) = 1" in sql
        assert "tupleElement(latest_metric_state, 6) AS breakdown_value" in sql
    if filtered:
        assert f"tupleElement(latest_metric_state, {7 if breakdown else 5}) = 1" in sql
    observations = [(2, ratio), (6, ratio)]
    weighted = scalar_result(
        expression(sql, "value").replace("metric_sampling_ratio", probability),
        observations,
    )
    effective = ratio if ratio is not None and 0 < ratio <= 1 else 1
    assert weighted == pytest.approx(2 / effective)
    estimated = scalar_result(
        estimated.replace("metric_sampling_ratio", probability), observations
    )
    assert estimated == expected
    rows = [{"time_bucket": START, "value": weighted, "estimated": estimated}]
    if breakdown:
        rows[0]["breakdown_value"] = "gold"
    if period:
        assert "GROUPING SETS" in sql
        rows.append({**rows[0], "is_period_aggregate": 1})
    result = builder.format_results([(builder.metric_info(builder.metrics[0]), rows)])
    assert result["estimated"] is bool(expected)
    assert result["metrics"][0]["estimated"] is bool(expected)


@pytest.mark.parametrize("latest_state", [False, True])
@pytest.mark.parametrize("period", [False, True])
def test_v2_batched_unweighted_custom_metrics_share_exact_flag(latest_state, period):
    # Changed in lens #3820 P2-3: avg and sum are unweighted, so the batch
    # reads no sampling Map and shares one constant exact flag.
    query = custom_config()
    query["metrics"] = [
        custom_metric("avg"),
        {**custom_metric("sum"), "id": "quality_sum"},
    ]
    builder = DashboardQueryBuilderV2(query)
    builder.include_period_aggregate = period
    plan = builder.build_compatible_metric_group_query(latest_state=latest_state)
    assert plan is not None
    assert expression(plan.sql, "estimated") == "0"
    assert "fi.sampling.ratio" not in plan.sql
    assert plan.estimated_columns == ()
    row = {
        "time_bucket": START,
        "estimated": 0,
        **dict(zip(plan.value_columns, [4, 8], strict=False)),
    }
    if period:
        row["is_period_aggregate"] = 1
    complete, results = builder.metric_group_results(plan, [row])
    assert complete is True
    assert [rows[0]["value"] for _, rows in results] == [4, 8]
    formatted = builder.format_results(results)
    assert formatted["estimated"] is False
    assert all(item["estimated"] is False for item in formatted["metrics"])


@pytest.mark.parametrize("period", [False, True])
def test_v2_batched_mixed_weighting_keeps_one_scan_and_per_metric_flags(period):
    query = custom_config()
    query["metrics"] = [
        custom_metric("avg"),
        {**custom_metric("count"), "id": "quality_count"},
    ]
    builder = DashboardQueryBuilderV2(query)
    builder.include_period_aggregate = period
    # The latest-state custom source differs (only a weighted winner carries
    # the probability), so that mode runs two statements; the raw scan is one.
    assert builder.build_compatible_metric_group_query(latest_state=True) is None
    plan = builder.build_compatible_metric_group_query(latest_state=False)
    assert plan is not None, (
        "Narrowing unweighted reads must not split a compatible batch"
    )
    assert len(plan.estimated_columns) == 2
    assert "AS estimated" not in plan.sql
    assert f"0 AS {plan.estimated_columns[0]}" in plan.sql
    assert re.search(rf"max\([^\n]*< 1\) AS {plan.estimated_columns[1]}", plan.sql)
    row = {
        "time_bucket": START,
        **dict(zip(plan.value_columns, [4, 8], strict=True)),
        **dict(zip(plan.estimated_columns, [0, 1], strict=True)),
    }
    if period:
        row["is_period_aggregate"] = 1
    complete, results = builder.metric_group_results(plan, [row])
    assert complete is True
    assert [rows[0]["value"] for _, rows in results] == [4, 8]
    assert [rows[0]["estimated"] for _, rows in results] == [0, 1]
    formatted = builder.format_results(results)
    assert formatted["estimated"] is True
    assert [item["estimated"] for item in formatted["metrics"]] == [False, True]
    with pytest.raises(ValueError, match="malformed"):
        builder.metric_group_results(
            plan, [{k: v for k, v in row.items() if k != plan.estimated_columns[1]}]
        )
