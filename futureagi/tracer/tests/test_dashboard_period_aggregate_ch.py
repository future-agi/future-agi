"""ClickHouse proof of the dashboard whole-window ``aggregate_value``.

Seven traces over three days (2, 2 and 3 a day): the 7D Trace Count Metric card
showed the mean of the daily buckets instead of the window total. Oracle: the
same builder read with one month bucket covering the window, so the window
value is computed without the grouping set.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2.query_builders.dashboard import (
    DashboardQueryBuilderV2,
)
from tracer.tests.test_dashboard_narrow_replay_ch25 import _SPANS_DDL
from tracer.tests.test_openrouter_broadcast_list_rollups_ch25 import _TRACES_DDL

pytestmark = pytest.mark.integration

ORG = "22222222-2222-4222-8222-222222222222"
WORKSPACE = "33333333-3333-4333-8333-333333333333"
PROJECT = "11111111-1111-4111-8111-111111111111"
DAY0 = datetime(2026, 10, 22, 12, 0, 0, tzinfo=UTC)
TRACES_PER_DAY = (2, 2, 3)
# Uneven root latencies, so the window p95 differs from the mean of daily p95s.
ROOT_LATENCIES = ((100, 900), (200, 250), (300, 350, 5000))
MODELS = ("gpt", "claude")


@pytest.fixture(scope="module")
def ch_rows():
    with (
        _ch_test_owned_database("test_dashboard_period_aggregate_") as db,
        _ch_test_native_client(database=db) as client,
    ):
        client.execute(
            f"CREATE TABLE spans ({_SPANS_DDL}) "
            "ENGINE=ReplacingMergeTree(_version, is_deleted) "
            "ORDER BY (project_id, observation_type, service_name, "
            "toStartOfHour(start_time), trace_id, id)"
        )
        client.execute(_TRACES_DDL)
        traces, spans = [], []
        for day, count in enumerate(TRACES_PER_DAY):
            for index in range(count):
                trace_id = str(uuid4())
                start = DAY0 + timedelta(days=day, minutes=index)
                model = MODELS[index % 2]
                traces.append((trace_id, PROJECT, 1))
                root_id = f"root-{trace_id}"
                spans.append(
                    (
                        root_id,
                        trace_id,
                        PROJECT,
                        start,
                        "",
                        ROOT_LATENCIES[day][index],
                        model,
                        0.01 * (day + 1) * (index + 1),
                        1,
                    )
                )
                spans.append(
                    (
                        f"child-{trace_id}",
                        trace_id,
                        PROJECT,
                        start + timedelta(seconds=1),
                        root_id,
                        10,
                        model,
                        0.001,
                        1,
                    )
                )
        client.execute("INSERT INTO traces (id, project_id, _version) VALUES", traces)
        client.execute(
            "INSERT INTO spans (id, trace_id, project_id, start_time, "
            "parent_span_id, latency_ms, model, cost, _version) VALUES",
            spans,
        )
        yield client


def _metric(name: str, aggregation: str) -> dict:
    return {
        "id": name,
        "name": name,
        "type": "system_metric",
        "source": "traces",
        "aggregation": aggregation,
    }


def _read(client, metric, *, granularity, period, breakdowns=None):
    """Return (formatted metric, raw bucket rows) for one builder read."""
    builder = DashboardQueryBuilderV2(
        {
            "project_ids": [PROJECT],
            "organization_id": ORG,
            "workspace_id": WORKSPACE,
            "granularity": granularity,
            "time_range": {
                "custom_start": DAY0.replace(hour=0).isoformat(),
                "custom_end": (DAY0.replace(hour=0) + timedelta(days=3)).isoformat(),
            },
            "metrics": [metric],
            "filters": [],
            "breakdowns": breakdowns or [],
        }
    )
    builder._latest_state_spans_required = True
    builder.include_period_aggregate = period
    sql, params = builder.build_metric_query(metric)
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [column[0] for column in columns]
    records = [dict(zip(names, row, strict=True)) for row in rows]
    formatted = builder.format_results(
        [(builder.metric_info(metric), records)], gate_breakdowns=False
    )["metrics"][0]
    buckets = sorted(
        (
            (str(r.get("breakdown_value", "total")), r["time_bucket"], r["value"])
            for r in records
            if not r.get("is_period_aggregate")
        ),
        key=lambda item: (item[0], item[1]),
    )
    return formatted, buckets


def _bucket_values(buckets, name="total"):
    return [value for series, _time, value in buckets if series == name]


@pytest.mark.parametrize(
    "name,aggregation",
    [("trace_count", "count_distinct"), ("latency", "p95"), ("cost", "avg")],
)
def test_window_value_matches_a_single_bucket_read(ch_rows, name, aggregation):
    metric = _metric(name, aggregation)

    daily, daily_buckets = _read(ch_rows, metric, granularity="day", period=True)
    plain, plain_buckets = _read(ch_rows, metric, granularity="day", period=False)
    _whole, whole_buckets = _read(ch_rows, metric, granularity="month", period=False)

    (series,) = daily["series"]
    (window_value,) = _bucket_values(whole_buckets)
    # format_results rounds the published value to 6 places.
    assert series["aggregate_value"] == pytest.approx(window_value, abs=1e-6)
    # The grouping set leaves the bucket rows unchanged.
    assert daily_buckets == plain_buckets
    assert len(daily_buckets) == len(TRACES_PER_DAY)
    assert "aggregate_value" not in plain["series"][0]


def test_trace_count_is_the_window_total_not_the_daily_mean(ch_rows):
    result, buckets = _read(
        ch_rows,
        _metric("trace_count", "count_distinct"),
        granularity="day",
        period=True,
    )

    (series,) = result["series"]
    assert _bucket_values(buckets) == list(TRACES_PER_DAY)
    assert series["aggregate_value"] == sum(TRACES_PER_DAY)


def test_p95_is_over_the_window_not_the_mean_of_daily_p95s(ch_rows):
    result, buckets = _read(
        ch_rows, _metric("latency", "p95"), granularity="day", period=True
    )

    (series,) = result["series"]
    daily_p95 = _bucket_values(buckets)
    assert daily_p95 == [900, 250, 5000]
    assert series["aggregate_value"] == 5000


def test_breakdown_series_each_carry_their_window_value(ch_rows):
    metric = _metric("latency", "p95")
    breakdowns = [{"name": "model", "type": "system_metric"}]

    daily, _ = _read(
        ch_rows, metric, granularity="day", period=True, breakdowns=breakdowns
    )
    _whole, whole_buckets = _read(
        ch_rows, metric, granularity="month", period=False, breakdowns=breakdowns
    )

    expected = {name: value for name, _time, value in whole_buckets}
    actual = {s["name"]: s["aggregate_value"] for s in daily["series"]}
    assert set(actual) == set(MODELS)
    assert actual == pytest.approx(expected, abs=1e-6)
