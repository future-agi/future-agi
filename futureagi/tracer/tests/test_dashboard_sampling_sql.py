"""Offline sampling SQL contracts, not ClickHouse execution qualification.

The scalar arithmetic checks execute the actual emitted value/estimated
expressions in SQLite, replacing only ClickHouse Map reads and registering its
scalar spellings. Identity and query-shape checks inspect the real SQL. They do
not require a particular sampling helper, CTE name, or reciprocal spelling.
"""

import math
import re
import sqlite3
from copy import deepcopy

import pytest

from tracer.services.clickhouse.query_builders.dashboard import DashboardQueryBuilder
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)

pytestmark = pytest.mark.unit
PROJECT = "11111111-1111-4111-8111-111111111111"
LABEL = "44444444-4444-4444-4444-444444444444"
RATIO = "fi.sampling.ratio"


def config(metrics=None):
    return {
        "project_ids": [PROJECT],
        "organization_id": "22222222-2222-4222-8222-222222222222",
        "workspace_id": "33333333-3333-4333-8333-333333333333",
        "time_range": {
            "custom_start": "2026-09-09T00:00:00Z",
            "custom_end": "2026-09-11T00:00:00Z",
        },
        "granularity": "day",
        "metrics": metrics or [],
        "filters": [],
        "breakdowns": [],
    }


def metric(name, aggregation="sum", **extra):
    return {
        "id": name,
        "name": name,
        "type": "system_metric",
        "aggregation": aggregation,
        **extra,
    }


@pytest.fixture(
    params=[DashboardQueryBuilder, DashboardQueryBuilderV2], ids=["v1", "v2"]
)
def builder_type(request):
    return request.param


def compile_metric(builder_type, item, query=None, *, period=False):
    query = config([item]) if query is None else query
    before = deepcopy((query, item))
    builder = builder_type(query)
    builder.include_period_aggregate = period
    sql, params = builder.build_metric_query(item)
    assert (query, item) == before
    assert set(re.findall(r"%\((\w+)\)s", sql)) <= params.keys()
    assert list(params["project_ids"]) == [PROJECT]
    return builder, sql, params


def projections(sql):
    """Find the outer SELECT list, ignoring nested CTEs and quoted strings."""
    depth, quoted, start, parts = 0, False, None, []
    index = 0
    while index < len(sql):
        char = sql[index]
        if char == "'":
            if quoted and index + 1 < len(sql) and sql[index + 1] == "'":
                index += 2
                continue
            quoted = not quoted
        elif not quoted:
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            elif depth == 0:
                if start is None and re.match(r"SELECT\b", sql[index:], re.I):
                    start = index + 6
                    index += 5
                elif start is not None and re.match(r"FROM\b", sql[index:], re.I):
                    parts.append(sql[start:index].strip())
                    return parts
                elif start is not None and char == ",":
                    parts.append(sql[start:index].strip())
                    start = index + 1
        index += 1
    raise AssertionError(f"No outer SELECT/FROM in SQL: {sql}")


def expression(sql, alias):
    suffix = re.compile(rf"\s+AS\s+{re.escape(alias)}\s*$", re.I)
    candidates = [
        suffix.sub("", part) for part in projections(sql) if suffix.search(part)
    ]
    assert len(candidates) == 1, f"Expected one {alias!r} projection in {sql}"
    return candidates[0]


def bound_sampling_sql(sql, params):
    """Permit either a constant or parameterized attribute key."""
    for key, value in params.items():
        if value == RATIO:
            sql = sql.replace(f"%({key})s", f"'{RATIO}'")
    return sql


def scalar_result(sql_expression, rows):
    """Evaluate emitted numeric aggregate arithmetic without a database service.

    None models an absent Map key (ClickHouse reads zero); zero/NaN/infinite
    inputs below deliberately exercise legacy invalid values as well as ingest.
    This is only a scalar-expression adapter, not a second weighting algorithm.
    """
    map_read = (
        r"(?:\b\w+\.)?(?:span_attr_num|attrs_number)\s*\[\s*'fi\.sampling\.ratio'\s*\]"
    )
    translated = re.sub(
        r"mapContains\(\s*(?:\w+\.)?(?:span_attr_num|attrs_number)\s*,\s*'fi\.sampling\.ratio'\s*\)",
        "(sampling_ratio IS NOT NULL)",
        sql_expression,
        flags=re.I,
    )
    translated = re.sub(map_read, "COALESCE(sampling_ratio, 0.0)", translated)
    # These bounded-ratio fixtures model validated writers. Upgrade tests bind
    # the actual persisted string-map value before calling this adapter.
    translated = re.sub(
        r"(?:\b\w+\.)?(?:span_attr_str|attrs_string)\['fi\.sampling\.ratio\.validated'\]",
        "'true'",
        translated,
    )
    with sqlite3.connect(":memory:") as db:
        db.create_function("if", 3, lambda condition, yes, no: yes if condition else no)
        db.create_function(
            "isFinite", 1, lambda value: value is not None and math.isfinite(value)
        )
        db.create_function("isNaN", 1, lambda value: value is None or math.isnan(value))
        db.create_function(
            "isInfinite", 1, lambda value: value is not None and math.isinf(value)
        )
        db.create_function(
            "toFloat64", 1, lambda value: float(value) if value is not None else None
        )
        db.create_function(
            "toUInt8", 1, lambda value: int(value) if value is not None else None
        )
        db.create_function("divide", 2, lambda lhs, rhs: lhs / rhs if rhs else None)
        db.create_function("greatest", -1, max)
        db.create_function("least", -1, min)
        db.create_function(
            "multiIf",
            -1,
            lambda *args: next(
                (args[i + 1] for i in range(0, len(args) - 1, 2) if args[i]), args[-1]
            ),
        )
        db.execute("CREATE TABLE observations(cost REAL, sampling_ratio REAL)")
        db.executemany("INSERT INTO observations VALUES (?, ?)", rows)
        return db.execute(f"SELECT {translated} FROM observations").fetchone()[0]


@pytest.mark.parametrize(
    "name,column",
    [
        ("cost", "cost"),
        ("tokens", "total_tokens"),
        ("input_tokens", "prompt_tokens"),
        ("output_tokens", "completion_tokens"),
        ("prompt_tokens", "prompt_tokens"),
        ("completion_tokens", "completion_tokens"),
        ("total_tokens", "total_tokens"),
    ],
)
def test_money_and_token_sums_weight_each_observation(builder_type, name, column):
    _, sql, params = compile_metric(builder_type, metric(name))
    sql = bound_sampling_sql(sql, params)
    value = expression(sql, "value")
    assert RATIO in value, "Sampling must affect the aggregate, not just its metadata"
    assert re.search(rf"\b{column}\b", value)
    # Mixed probabilities rule out sum(value)/avg(ratio), and the inverse
    # weighting direction is checked numerically rather than by a SQL spelling.
    value = re.sub(rf"\b{column}\b", "cost", value)
    assert scalar_result(
        value, [(2, 0.25), (3, 0.5), (5, 1), (7, None)]
    ) == pytest.approx(26)
    estimated = re.sub(rf"\b{column}\b", "cost", expression(sql, "estimated"))
    assert scalar_result(estimated, [(2, 0.25), (3, 0.5), (5, 1), (7, None)]) == 1
    assert "parent_span_id" not in sql, "Cost/tokens include child spans"


@pytest.mark.parametrize(
    "ratio", [None, 0, -0.25, 1.01, float("inf"), -float("inf"), float("nan"), 1.0]
)
def test_absent_or_invalid_probability_is_identity_weight_not_estimated(
    builder_type, ratio
):
    _, sql, params = compile_metric(builder_type, metric("cost"))
    sql = bound_sampling_sql(sql, params)
    assert RATIO in sql
    assert scalar_result(expression(sql, "value"), [(7, ratio)]) == pytest.approx(7)
    assert scalar_result(expression(sql, "estimated"), [(7, ratio)]) == 0


@pytest.mark.parametrize("ratio", [0.5, 0.25, 0.1])
def test_valid_probability_has_reciprocal_weight_and_estimated_flag(
    builder_type, ratio
):
    _, sql, params = compile_metric(builder_type, metric("cost"))
    sql = bound_sampling_sql(sql, params)
    assert scalar_result(expression(sql, "value"), [(7, ratio)]) == pytest.approx(
        7 / ratio
    )
    assert scalar_result(expression(sql, "estimated"), [(7, ratio)]) == 1


@pytest.mark.parametrize(
    "name,identity", [("trace_count", "trace_id"), ("span_count", "id")]
)
@pytest.mark.parametrize("aggregation", ["count", "count_distinct"])
def test_weighted_counts_deduplicate_identities_not_weights_or_span_rows(
    builder_type, name, identity, aggregation
):
    _, sql, params = compile_metric(builder_type, metric(name, aggregation))
    sql = bound_sampling_sql(sql, params)
    value = expression(sql, "value")
    assert RATIO in sql
    expression(sql, "estimated")
    # Two spans in the same trace at p=.25 represent FOUR traces, not eight.
    # Two distinct spans at that probability represent EIGHT spans, not four.
    # Allow unique-array reductions, unique-count strata, or identity-grouped
    # subqueries; do not insist on one particular implementation of this math.
    identity_pattern = rf"\b{identity}\b"
    if builder_type is DashboardQueryBuilderV2 and identity == "id":
        identity_pattern = r"\b(?:id|span_id)\b"
    identity_in_unique_value = re.search(identity_pattern, value) and re.search(
        r"(?:uniq\w*|groupUniqArray|distinct)\s*\(", value, re.I
    )
    identity_in_subquery = any(
        re.search(identity_pattern, clause)
        for clause in re.findall(r"(?:GROUP BY|SELECT DISTINCT)\s+([^\n]+)", sql, re.I)
        if "time_bucket" in clause
    )
    assert identity_in_unique_value or identity_in_subquery, (
        "Weighted counts must retain identity-aware deduplication; a plain "
        "sum(1/ratio), or sumDistinct(weight), changes trace/span count semantics"
    )
    assert (
        not re.fullmatch(r"\s*(?:sum|sumDistinct)\s*\([^\n]*\)\s*", value, re.I)
        or identity_in_subquery
    )
    assert "parent_span_id" not in sql, (
        "Trace identity counting must not discard child-only traces"
    )


@pytest.mark.parametrize(
    "name,column",
    [("cost", "cost"), ("tokens", "total_tokens"), ("latency", "latency_ms")],
)
@pytest.mark.parametrize(
    "aggregation,function",
    [
        ("avg", "avg"),
        ("min", "min"),
        ("max", "max"),
        ("median", "quantileExact(0.5)"),
        ("p95", "quantileExact(0.95)"),
        ("p99", "quantileExact(0.99)"),
    ],
)
def test_distribution_statistics_do_not_weight_observations(
    builder_type, name, column, aggregation, function
):
    _, sql, _ = compile_metric(builder_type, metric(name, aggregation))
    assert expression(sql, "value") == f"{function}({column})"


@pytest.mark.parametrize(
    "name,aggregation,expected",
    [
        ("latency", "sum", "sum(latency_ms)"),
        ("model", "count", "uniqExact(model)"),
        (
            "error_rate",
            "avg",
            "avg(CASE WHEN status='ERROR' THEN 1.0 ELSE 0.0 END) * 100",
        ),
    ],
)
def test_unrelated_system_metrics_keep_their_existing_math(
    builder_type, name, aggregation, expected
):
    _, sql, _ = compile_metric(builder_type, metric(name, aggregation))
    # Parenthesization and the float spelling of the percent multiplier are
    # immaterial; the observation expression and aggregate must stay unchanged.
    value = expression(sql, "value")
    assert RATIO not in value
    assert expected.replace(" * 100", "") in value


def test_custom_numeric_sums_are_not_mistaken_for_money_or_tokens(builder_type):
    item = metric(
        "quality",
        type="custom_attribute",
        attribute_key="quality",
        attribute_type="number",
    )
    _, sql, params = compile_metric(builder_type, item)
    assert RATIO not in bound_sampling_sql(expression(sql, "value"), params)
    assert "sum(" in expression(sql, "value")


@pytest.mark.parametrize("shape", ["scalar-breakdown", "group-by", "annotation"])
@pytest.mark.parametrize("period", [False, True])
def test_weight_and_estimated_survive_breakdowns_and_period_grouping(
    builder_type, shape, period
):
    item = metric("cost")
    query = config([item])
    if shape == "annotation":
        query["breakdowns"] = [
            {
                "name": LABEL,
                "label_id": LABEL,
                "type": "annotation_metric",
                "output_type": "numeric",
            }
        ]
    elif shape == "group-by":
        query["group_by"] = {"type": "attribute", "key": "customer.tier", "limit": 2}
        query["breakdowns"] = [
            {
                "name": "customer.tier",
                "type": "custom_attribute",
                "attribute_type": "string",
            }
        ]
    else:
        query["breakdowns"] = [{"name": "model", "type": "system_metric"}]
    _, sql, params = compile_metric(builder_type, item, query, period=period)
    sql = bound_sampling_sql(sql, params)
    assert RATIO in sql
    assert "breakdown_value" in sql
    estimated = expression(sql, "estimated")
    assert estimated not in ("0", "false", "False"), (
        "Grouped estimates cannot be hard-coded exact"
    )
    if shape != "group-by":
        assert RATIO in expression(sql, "value")
    else:
        # Sampling must be projected through the row CTE. Either carry the
        # numeric Map itself or a derived ratio/weight (including in a tuple);
        # no particular helper signature or projection name is required.
        row_projection = sql.split("FROM", 1)[0]
        assert RATIO in row_projection or re.search(
            r"\b(?:span_attr_num|attrs_number)\b", row_projection
        )
    if shape == "annotation":
        assert re.search(
            r"s\.(?:span_attr_num|attrs_number)\[", expression(sql, "value")
        )
        assert params["_ann_bd_label_0"] == LABEL
    if period:
        assert "GROUPING SETS" in sql
        assert "is_period_aggregate" in sql
        assert not re.search(r"sum\s*\(\s*value\s*\)", sql, re.I), (
            "Period totals must aggregate source rows"
        )
