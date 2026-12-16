"""Exercise the aggregates emitted for a small cohort, without a ClickHouse service.

The ratio validation and latest-winner projection have their own SQL tests. Here
we supply already-effective ratios and evaluate the database's outer reduction.
"""

import json
import math
import re
import sqlite3

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_sampling_custom import (
    START,
    custom_config,
    custom_metric,
)
from tracer.tests.test_dashboard_sampling_sql import LABEL, config, expression, metric

pytestmark = pytest.mark.unit
BUILDERS = [DashboardQueryBuilder, DashboardQueryBuilderV2]
ZERO_UUID = "00000000-0000-0000-0000-000000000000"
SESSION = "11111111-1111-4111-8111-111111111111"


def compile_query(monkeypatch, builder_type, item, shape):
    query = custom_config(shape="grouped") if shape == "grouped" else config()
    if shape == "annotation":
        query["breakdowns"] = [
            {
                "name": LABEL,
                "label_id": LABEL,
                "type": "annotation_metric",
                "output_type": "numeric",
            }
        ]
    query["metrics"] = [item]
    builder = builder_type(query)
    monkeypatch.setattr(
        builder, "_sampling_ratio_expression", lambda: "effective_ratio"
    )
    if shape == "latest":
        return builder._build_metric_query_for_snapshot_mode(item, latest_state=True)[0]
    return builder.build_metric_query(item)[0]


class MaxIf:
    """SQLite equivalent of ClickHouse's conditional max for boolean flags."""

    def __init__(self):
        self.maximum = 0

    def step(self, value, condition):
        if condition and value is not None:
            self.maximum = max(self.maximum, value)

    def finalize(self):
        return self.maximum


def reduce_projection(sql, alias, rows, *, column="cost"):
    """Bind the input operand and ratio at the outer aggregate's source boundary."""
    projected = expression(sql, alias)
    projected = re.sub(
        r"\b(?:group|metric)_sampling_ratio\b", "effective_ratio", projected
    )
    projected = re.sub(r"\b(?:group_metric_value|metric_value)\b", column, projected)
    projected = re.sub(r"\bs\.(?=\w)", "", projected)
    projected = re.sub(r"\buniqExact\(", "count(DISTINCT ", projected)
    with sqlite3.connect(":memory:") as db:
        db.create_function("if", 3, lambda test, yes, no: yes if test else no)
        db.create_function("isNotNull", 1, lambda value: value is not None)
        db.create_function("toUUID", 1, lambda value: value)
        db.create_function("toUInt8", 1, int)
        db.create_aggregate("maxIf", 2, MaxIf)
        db.execute(f"CREATE TABLE spans ({column}, effective_ratio REAL)")
        db.executemany("INSERT INTO spans VALUES (?, ?)", rows)
        return db.execute(f"SELECT {projected} FROM spans").fetchone()[0]


@pytest.mark.parametrize("builder_type", BUILDERS, ids=["v1", "v2"])
@pytest.mark.parametrize("shape", ["ordinary", "grouped", "annotation"])
@pytest.mark.parametrize("name", ["latency", "cost"])
def test_row_count_weights_every_matched_span(monkeypatch, builder_type, shape, name):
    sql = compile_query(monkeypatch, builder_type, metric(name, "count"), shape)
    # v1 cost/latency may be NULL: unlike count(column), count() still counts it.
    rows = [(None if builder_type is DashboardQueryBuilder else 0, 0.25), (5, 1)]
    column = "latency_ms" if name == "latency" else "cost"
    if name == "latency":
        assert "parent_span_id" in sql  # The root-only cohort still applies.
    assert reduce_projection(sql, "value", rows, column=column) == 5
    assert reduce_projection(sql, "estimated", rows, column=column) == 1


@pytest.mark.parametrize(
    "builder_type,shape",
    [
        (DashboardQueryBuilder, "ordinary"),
        (DashboardQueryBuilder, "grouped"),
        (DashboardQueryBuilderV2, "ordinary"),
        (DashboardQueryBuilderV2, "grouped"),
        (DashboardQueryBuilderV2, "latest"),
    ],
)
def test_custom_row_count_weights_only_present_attributes(
    monkeypatch, builder_type, shape
):
    sql = compile_query(monkeypatch, builder_type, custom_metric("count"), shape)
    assert re.search(
        r"mapContains\(\s*(?:custom_metric_source\.)?(?:attrs_number|span_attr_num),"
        r"\s*%\(custom_metric_attr_key\)s\s*\)",
        sql,
    )
    if shape == "latest":
        assert "tupleElement(latest_metric_state, 3) = 1" in sql
    # These are rows surviving attribute presence, including a measured zero.
    rows = [(0, 0.25), (9, 0.5)]
    assert reduce_projection(sql, "value", rows) == 6
    assert reduce_projection(sql, "estimated", rows) == 1


@pytest.mark.parametrize("builder_type", BUILDERS, ids=["v1", "v2"])
@pytest.mark.parametrize("shape", ["ordinary", "grouped", "annotation"])
def test_session_count_only_discloses_sampling_of_real_sessions(
    monkeypatch, builder_type, shape
):
    sql = compile_query(
        monkeypatch, builder_type, metric("session_count", "count"), shape
    )
    # Flat/annotation paths must actually evaluate nullIf on the sentinel UUID;
    # the grouped outer query sees NULL because this conversion is in the row CTE.
    if shape == "grouped":
        assert re.search(
            r"nullIf\(trace_session_id,\s*toUUID\('[\d-]+'\)\) AS group_metric_value",
            sql,
        )
    absent = None if shape == "grouped" else ZERO_UUID
    rows = [(SESSION, 1), (absent, 0.25), (None, 0.5)]
    assert reduce_projection(sql, "value", rows, column="trace_session_id") == 1
    assert reduce_projection(sql, "estimated", rows, column="trace_session_id") == 0
    # A distinct count is not extrapolated, but a sampled contributor still
    # labels it estimated: sampling can drop whole sessions (local lens on r9).
    assert (
        reduce_projection(
            sql, "estimated", [*rows, (SESSION, 0.5)], column="trace_session_id"
        )
        == 1
    )


@pytest.mark.parametrize("shape", ["ordinary", "grouped"])
@pytest.mark.parametrize("aggregation", ["sum", "avg"])
def test_nullable_cost_does_not_mark_aggregate_estimated(
    monkeypatch, shape, aggregation
):
    sql = compile_query(
        monkeypatch, DashboardQueryBuilder, metric("cost", aggregation), shape
    )
    rows = [(None, 0.25), (0, 1)]
    assert reduce_projection(sql, "value", rows) == 0
    assert reduce_projection(sql, "estimated", rows) == 0
    # Changed in lens #3820 P2-3: only the weighted sum reads the probability;
    # an average stays exact-labeled and keeps its narrow column read.
    expected = 1 if aggregation == "sum" else 0
    assert reduce_projection(sql, "estimated", [*rows, (0, 0.25)]) == expected


def test_overflowing_sample_weight_yields_json_null_and_keeps_sampling_flag():
    ratio = math.nextafter(0.0, 1.0)  # Valid Float64 probability, inverse overflows.
    overflow = 1.0 / ratio
    assert math.isinf(overflow)
    item = metric("cost")
    builder = DashboardQueryBuilder(config([item]))
    row = {"time_bucket": START, "value": overflow, "estimated": 1}
    formatted = builder.format_results(
        [(item, [row, {**row, "is_period_aggregate": 1}])]
    )
    output = formatted["metrics"][0]
    series = output["series"][0]
    assert series["data"][0] == {"timestamp": START.isoformat(), "value": None}
    assert series["aggregate_value"] is None
    assert output["estimated"] is formatted["estimated"] is True
    json.dumps(formatted, allow_nan=False)
