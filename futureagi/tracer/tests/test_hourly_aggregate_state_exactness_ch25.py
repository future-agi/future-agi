"""Real-ClickHouse parity for the unfiltered aggregate-state route's exactness.

Nonmonetary unfiltered Observe graphs and unfiltered dashboard span widgets
read ``spans``'s hourly aggregate projections. Observe cost instead reads
latest-live monetary facts and is compared to that independent oracle. Those projections are
built per physical part: they carry no latest-version reduction and no
``is_deleted`` predicate. On ``ReplacingMergeTree(_version, is_deleted)`` that
means

* before a merge, every version of a row is counted;
* after ``OPTIMIZE ... FINAL``, the surviving version of a deleted row is the
  tombstone itself, and ordinary merges keep it, so it is still counted.

The latest-live answer (``FINAL`` with ``is_deleted = 0``) differs from the
route's numbers in both cases. The route may publish numbers that differ from
latest-live, but only if it does not also say ``query_exact``. That
implication is what this module checks, on the statements the product entry
points actually emit, with the aggregate projection forced so a silent base
scan cannot stand in for it.

The concrete numbers are pinned too, so the documented approximation is a
measured fact rather than a comment.

The Observe graph reads the hours that hold a deleted span from the latest live
spans instead, so deleted and moved spans leave its numbers, merged or not.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from clickhouse_driver import Client

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse import graph_dispatch
from tracer.views import dashboard as dashboard_view
from tracer.views.dashboard import _read_dashboard_rollup_fast_path

pytestmark = pytest.mark.integration

PROJECT_ID = "00000000-0000-4000-8000-000000000001"

# The production replacement key and engine, and the production aggregate
# projection over (project_id, hour, observation_type, status, model,
# provider), including its doubled -State.
_SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String DEFAULT 'span',
    service_name String DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    name String DEFAULT '',
    parent_span_id String DEFAULT '',
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    status String DEFAULT 'OK',
    model String DEFAULT '',
    provider String DEFAULT '',
    cost Float64,
    total_tokens Int32 DEFAULT 0,
    prompt_tokens Int32 DEFAULT 0,
    completion_tokens Int32 DEFAULT 0,
    latency_ms Int32 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0,
    _version UInt64,
    PROJECTION proj_metrics_hourly (
        SELECT
            project_id,
            toStartOfHour(start_time) AS hour,
            observation_type,
            status,
            model,
            provider,
            countState(),
            sumState(cost),
            sumState(total_tokens),
            sumState(prompt_tokens),
            sumState(completion_tokens),
            quantilesTDigestState(0.5, 0.95, 0.99)(latency_ms)
        GROUP BY project_id, hour, observation_type, status, model, provider
    )
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY toDate(start_time)
ORDER BY (project_id, observation_type, service_name,
          toStartOfHour(start_time), trace_id, id)
SETTINGS deduplicate_merge_projection_mode = 'rebuild'
"""

# One insert per tuple list, so each lands in its own part. Row shape:
# (trace/span id, cost, is_deleted, _version). ``product`` is the states alone,
# which the dashboard reader sends; ``graph_count`` is the Observe graph's
# traffic, whose hours holding a deleted span are read latest-live.
_SCENARIOS = {
    # A is corrected from 10 to 20 and never merged.
    "versions_before_merge": {
        "inserts": [[("a", 10.0, 0, 1)], [("a", 20.0, 0, 2)]],
        "optimize_final": False,
        "product": (2, 30.0),
        "graph_count": 2,
        "latest_live": (1, 20.0),
    },
    # Control: once merged, the superseded version is gone and the route
    # agrees with latest-live.
    "versions_after_optimize_final": {
        "inserts": [[("a", 10.0, 0, 1)], [("a", 20.0, 0, 2)]],
        "optimize_final": True,
        "product": (1, 20.0),
        "graph_count": 1,
        "latest_live": (1, 20.0),
    },
    # B is inserted live at 99 and then deleted. Merging keeps the tombstone.
    "retained_delete_after_optimize_final": {
        "inserts": [
            [("a", 20.0, 0, 1), ("b", 99.0, 0, 1)],
            [("b", 99.0, 1, 2)],
        ],
        "optimize_final": True,
        "product": (2, 119.0),
        "graph_count": 1,
        "latest_live": (1, 20.0),
    },
    # Both at once, unmerged: the review's counterexample.
    "versions_and_delete_before_merge": {
        "inserts": [
            [("a", 10.0, 0, 1), ("b", 99.0, 0, 1)],
            [("a", 20.0, 0, 2), ("b", 99.0, 1, 2)],
        ],
        "optimize_final": False,
        "product": (4, 228.0),
        "graph_count": 1,
        "latest_live": (1, 20.0),
    },
}


# conftest resolves the live target and, on an opted-in port, proves it is the
# test sidecar before any DDL.
@pytest.fixture(scope="module")
def ch_database():
    with _ch_test_owned_database("test_agg_exact_") as database:
        yield database


@pytest.fixture()
def ch_client(ch_database):
    """A client on the test database with a fresh ``spans``, dropped on exit.

    The product statements name ``spans`` unqualified, so the table has to be
    called exactly that inside the test-owned database.
    """

    with _ch_test_native_client(database=ch_database) as client:
        client.execute(_SPANS_DDL)
        try:
            yield client
        finally:
            client.execute("DROP TABLE IF EXISTS spans SYNC")


class _LiveAnalytics:
    """Force hourly-state projections, never the monetary latest-row replay.

    A nonmonetary statement that stops using its projection still raises;
    cost's separately asserted raw source must retain versions/tombstones.
    Neither the look for deleted spans nor a statement replaying the hours it
    found is forced: where those hours are the whole fixture, no projection is
    left to read. ``test_hourly_aggregate_state_route_live_ch`` plans the latter.
    """

    supports_per_query_read_settings = True

    def __init__(self, client: Client):
        self._client = client
        self.queries: list[str] = []

    def _forces_projection(self, query):
        return not any(
            mark in query
            for mark in ("graph_monetary_spans", "is_deleted = 1", "spans FINAL")
        ) and not query.lstrip().startswith("EXPLAIN")

    def execute_ch_query(
        self, query, params, *, timeout_ms, settings, server_execution_cap_ms=None
    ):
        del timeout_ms, server_execution_cap_ms
        self.queries.append(query)
        bound = {
            key: tuple(value) if isinstance(value, list) else value
            for key, value in (params or {}).items()
        }
        rows, columns = self._client.execute(
            query,
            bound,
            with_column_types=True,
            settings={
                **(settings or {}),
                "optimize_use_projections": 1,
                "force_optimize_projection": int(self._forces_projection(query)),
            },
        )
        names = [name for name, _type in columns]
        return SimpleNamespace(
            data=[dict(zip(names, row, strict=True)) for row in rows],
            columns=names,
        )


def _load(client: Client, scenario: dict, hour: datetime) -> None:
    client.execute("SYSTEM STOP MERGES spans")
    for batch in scenario["inserts"]:
        client.execute(
            "INSERT INTO spans"
            " (project_id, start_time, trace_id, id, cost, is_deleted, _version)"
            " VALUES",
            [
                (uuid.UUID(PROJECT_ID), hour, row_id, row_id, cost, deleted, version)
                for row_id, cost, deleted, version in batch
            ],
        )
    if scenario["optimize_final"]:
        client.execute("SYSTEM START MERGES spans")
        client.execute("OPTIMIZE TABLE spans FINAL")


def _latest_live(client: Client) -> tuple[int, float]:
    ((count, cost),) = client.execute(
        "SELECT count(), sum(cost) FROM spans FINAL WHERE is_deleted = 0"
    )
    return int(count), float(cost)


def _fixture_hour() -> datetime:
    # Inside the dashboard's relative 30D preset and away from its edges.
    return (datetime.now(UTC) - timedelta(days=1)).replace(
        minute=0, second=0, microsecond=0
    )


def _date_filter(hour: datetime) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (hour - timedelta(days=1)).isoformat(),
                (hour + timedelta(days=1)).isoformat(),
            ],
        },
    }


def _graph_total(response: dict) -> float:
    return sum(float(point["value"] or 0) for point in response["data"])


@pytest.mark.parametrize("scenario_name", sorted(_SCENARIOS))
def test_unfiltered_graph_claims_exact_only_on_latest_live_numbers(
    ch_client, scenario_name
):
    scenario = _SCENARIOS[scenario_name]
    hour = _fixture_hour()
    _load(ch_client, scenario, hour)
    oracle = _latest_live(ch_client)
    assert oracle == scenario["latest_live"]

    analytics = _LiveAnalytics(ch_client)
    responses = {
        metric_id: graph_dispatch.fetch_system_metric_graph_ch(
            analytics=analytics,
            project_id=PROJECT_ID,
            filters=[_date_filter(hour)],
            interval="day",
            metric_id=metric_id,
            observe_type="span",
        )
        for metric_id in ("traffic", "cost")
    }
    for response in responses.values():
        assert response["query_status"] == "complete", response
        assert "FINAL" not in analytics.queries[-1].upper()

    # Traffic retains the aggregate-state route. Cost now proves latest-live
    # monetary facts before taking the per-span mean, independently of traffic.
    count = int(_graph_total(responses["traffic"]))
    average_cost = _graph_total(responses["cost"])
    oracle_count, oracle_cost = oracle
    assert count == scenario["graph_count"]
    assert average_cost == pytest.approx(oracle_cost / oracle_count)
    assert any("countMerge(n)" in query for query in analytics.queries)
    assert "AS graph_monetary_spans" in analytics.queries[-1]
    coverage = [point["cost_coverage"] for point in responses["cost"]["data"]]
    assert sum(point["known_subtotal"] for point in coverage) == pytest.approx(
        oracle_cost
    )
    assert sum(point["known_fact_count"] for point in coverage) == oracle_count
    assert all(point["unknown_fact_count"] == 0 for point in coverage)
    for metric_id, (product_value, oracle_value) in {
        "traffic": (count, oracle_count),
        "cost": (average_cost, oracle_cost / oracle_count),
    }.items():
        if responses[metric_id]["query_exact"]:
            assert product_value == pytest.approx(oracle_value), (
                f"{metric_id} published query_exact=true for {product_value},"
                f" but the latest-live answer is {oracle_value}"
            )


_WINDOW_BASE = datetime(2026, 6, 1, 10, tzinfo=UTC)
_WINDOW_MINUTES = ((0, 0), (15, 0), (31, 0), (45, 0), (59, 59))
_WINDOW_HOURS = range(5)


def _window_times() -> list[datetime]:
    return [
        _WINDOW_BASE + timedelta(hours=hour, minutes=minute, seconds=second)
        for hour in _WINDOW_HOURS
        for minute, second in _WINDOW_MINUTES
    ]


def _at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    return _WINDOW_BASE + timedelta(hours=hour, minutes=minute, seconds=second)


_WINDOWS = {
    "non_aligned_start": (_at(1, 31), _at(4)),
    "non_aligned_end": (_at(1), _at(3, 45)),
    "both_non_aligned": (_at(0, 31), _at(3, 45)),
    "both_inside_one_hour": (_at(2, 10), _at(2, 50)),
    "start_on_a_row_end_on_a_row": (_at(2, 15), _at(2, 45)),
    "non_aligned_start_aligned_end": (_at(2, 31), _at(3)),
    "aligned_start_non_aligned_end_in_same_hour": (_at(2), _at(2, 31)),
    "fully_aligned": (_at(1), _at(3)),
    "empty_aligned_window": (_at(2), _at(2)),
    # A start in the last second of an hour rounds up to the next hour, and an
    # end one second before an hour still includes the row at :59:59.
    "start_in_last_second_of_hour": (_at(1, 59, 59), _at(4)),
    "end_one_second_before_hour": (_at(1), _at(3, 0, -1)),
    "start_one_second_after_hour": (_at(1, 0, 1), _at(3)),
}


@pytest.mark.parametrize("window_name", sorted(_WINDOWS))
def test_hourly_source_counts_exactly_the_rows_in_the_window(ch_client, window_name):
    """The merged per-hour count equals the raw count in ``[start, end)``.

    Whole hours are read through the hourly key and the partial edge hours from
    raw rows; no hour outside the window may appear and no row may count twice.
    All bounds are whole seconds, the precision the source supports.
    """

    from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
        hourly_aggregate_state_source,
    )

    start, end = _WINDOWS[window_name]
    times = _window_times()
    ch_client.execute(
        "INSERT INTO spans"
        " (project_id, start_time, trace_id, id, cost, _version) VALUES",
        [
            (uuid.UUID(PROJECT_ID), moment, f"t{index}", f"t{index}", 1.0, 1)
            for index, moment in enumerate(times)
        ],
    )

    source = hourly_aggregate_state_source("project_id = %(project_id)s")
    params = {"project_id": PROJECT_ID, "start_date": start, "end_date": end}
    merged = dict(
        ch_client.execute(
            f"SELECT hour, countMerge(n) FROM {source} GROUP BY hour ORDER BY hour",
            params,
        )
    )
    raw = dict(
        ch_client.execute(
            "SELECT toStartOfHour(start_time) AS hour, count() FROM spans"
            " WHERE project_id = %(project_id)s"
            " AND start_time >= %(start_date)s AND start_time < %(end_date)s"
            " GROUP BY hour ORDER BY hour",
            params,
        )
    )
    expected: dict = {}
    for moment in times:
        if start <= moment < end:
            bucket = moment.replace(minute=0, second=0)
            expected[bucket] = expected.get(bucket, 0) + 1

    def _hours(counts):
        # The driver may hand back naive datetimes for a UTC column.
        return {
            (
                key.replace(tzinfo=UTC) if key.tzinfo is None else key.astimezone(UTC)
            ): int(value)
            for key, value in counts.items()
        }

    assert _hours(raw) == expected
    assert _hours(merged) == expected
    assert all(
        start.replace(minute=0, second=0) <= hour < end for hour in _hours(merged)
    )


def _utc(moment: datetime) -> datetime:
    # The driver may hand back naive datetimes for a UTC column.
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _hour_counts(times, start: datetime, end: datetime) -> dict:
    expected: dict = {}
    for moment in times:
        if start <= moment < end:
            bucket = moment.replace(minute=0, second=0, microsecond=0)
            expected[bucket] = expected.get(bucket, 0) + 1
    return expected


def test_hourly_source_floors_sub_second_bounds_to_the_second(ch_client):
    """Sub-second bounds are floored to the second, as the builder documents.

    The window is ``[floor(start), floor(end))`` at whole-second precision:
    rows between the floored and the given start are counted, rows between the
    floored and the given end are not.
    """

    from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
        hourly_aggregate_state_source,
    )

    start = _at(0, 15) + timedelta(microseconds=700_000)
    end = _at(4, 15) + timedelta(microseconds=300_000)
    times = [
        _at(0, 15),
        _at(0, 15) + timedelta(microseconds=500_000),
        _at(0, 15) + timedelta(microseconds=800_000),
        _at(2, 30),
        _at(4, 14, 59) + timedelta(microseconds=999_999),
        _at(4, 15),
        _at(4, 15) + timedelta(microseconds=200_000),
    ]
    ch_client.execute(
        "INSERT INTO spans"
        " (project_id, start_time, trace_id, id, cost, _version) VALUES",
        [
            (uuid.UUID(PROJECT_ID), moment, f"t{index}", f"t{index}", 1.0, 1)
            for index, moment in enumerate(times)
        ],
    )

    floored = _hour_counts(
        times, start.replace(microsecond=0), end.replace(microsecond=0)
    )
    # The fixture tells the two readings apart at both edges.
    assert floored == {_at(0): 3, _at(2): 1, _at(4): 1}
    assert _hour_counts(times, start, end) == {_at(0): 1, _at(2): 1, _at(4): 3}

    source = hourly_aggregate_state_source("project_id = %(project_id)s")
    merged = ch_client.execute(
        f"SELECT hour, countMerge(n) FROM {source} GROUP BY hour ORDER BY hour",
        {"project_id": PROJECT_ID, "start_date": start, "end_date": end},
    )
    assert {_utc(hour): int(count) for hour, count in merged} == floored


# One span through its life, a step per insert: (step, rows), each row
# (start time, cost, is_deleted, _version). A move retires the old key with a
# deleted copy and writes the span under its new hour, as the span writer does.
_LIFE = (
    ("created", [(_at(1, 5), 10.0, 0, 1)]),
    ("updated", [(_at(1, 5), 20.0, 0, 2)]),
    ("moved", [(_at(1, 5), 20.0, 1, 3), (_at(2, 5), 20.0, 0, 4)]),
    ("deleted", [(_at(2, 5), 20.0, 1, 5)]),
    ("written_again", [(_at(2, 5), 30.0, 0, 6)]),
)
# The hours holding a deleted copy after each step, before and after a merge.
_DELETED_HOURS = {
    ("created", False): (),
    ("created", True): (),
    ("updated", False): (),
    ("updated", True): (),
    ("moved", False): (_at(1),),
    ("moved", True): (_at(1),),
    ("deleted", False): (_at(2), _at(1)),
    ("deleted", True): (_at(2), _at(1)),
    # The newer live version replaces the deleted copy only once merged.
    ("written_again", False): (_at(2), _at(1)),
    ("written_again", True): (_at(1),),
}


@pytest.mark.parametrize("merged", [False, True], ids=["unmerged", "merged"])
@pytest.mark.parametrize("last_step", [step for step, _rows in _LIFE])
@pytest.mark.parametrize(
    "window",
    [(_at(0), _at(4)), (_at(1, 2), _at(3, 30))],
    ids=["whole_hours", "partial_first_and_last_hour"],
)
def test_hours_with_deleted_spans_count_the_latest_live_spans(
    ch_client, window, last_step, merged
):
    """Counts and sums per hour equal ``FINAL ... is_deleted = 0`` at each step.

    The span is updated, moved to another hour, deleted and written again, next
    to one unchanged span per hour. The hours holding no deleted copy come from
    the hourly states, the others from the spans. A superseded version with no
    deleted copy in its hour is still counted until a merge, as documented.
    """

    from tracer.services.clickhouse.query_builders.hourly_aggregate_states import (
        deleted_hours_query,
        hourly_aggregate_state_source,
        hours_to_replay,
    )

    def insert(project, rows):
        ch_client.execute(
            "INSERT INTO spans (project_id, start_time, trace_id, id, cost,"
            " total_tokens, is_deleted, _version) VALUES",
            [
                (uuid.UUID(project), at, name, name, cost, int(cost) * 3, dead, version)
                for name, at, cost, dead, version in rows
            ],
        )

    ch_client.execute("SYSTEM STOP MERGES spans")
    insert(PROJECT_ID, [(f"k{h}", _at(h, 20), 1.0, 0, 1) for h in range(4)])
    # Another project's deleted span marks no hour of this one.
    other = str(uuid.UUID(int=9))
    insert(other, [("x", _at(0, 6), 7.0, 1, 1), ("y", _at(3, 6), 7.0, 1, 1)])
    for step, rows in _LIFE:
        insert(PROJECT_ID, [("s", *row) for row in rows])
        if step == last_step:
            break
    if merged:
        ch_client.execute("SYSTEM START MERGES spans")
        ch_client.execute("OPTIMIZE TABLE spans FINAL")

    start, end = window
    scope = "project_id = %(project_id)s"
    params = {"project_id": PROJECT_ID, "start_date": start, "end_date": end}
    listed = ch_client.execute(deleted_hours_query(scope), params)
    hours = hours_to_replay(
        {"deleted_hour": hour, "stored_spans": stored} for hour, stored in listed
    )
    assert hours == tuple(
        hour.replace(tzinfo=None) for hour in _DELETED_HOURS[last_step, merged]
    )

    source = hourly_aggregate_state_source(
        scope, exact_hours_param="exact_hours" if hours else ""
    )
    read = ch_client.execute(
        "SELECT hour, countMerge(n), sumMerge(cost_sum), sumMerge(total_tokens_sum)"
        f" FROM {source} GROUP BY hour",
        {**params, "exact_hours": hours},
    )
    live = ch_client.execute(
        "SELECT toStartOfHour(start_time) AS hour, count(), sum(cost),"
        f" sum(total_tokens) FROM spans FINAL WHERE {scope} AND is_deleted = 0"
        " AND start_time >= %(start_date)s AND start_time < %(end_date)s"
        " GROUP BY hour",
        params,
    )
    expected = {_utc(hour): tuple(values) for hour, *values in live}
    if last_step == "updated" and not merged:
        count, cost, tokens = expected[_at(1)]
        expected[_at(1)] = (count + 1, cost + 10.0, tokens + 30)
    assert {_utc(hour): tuple(values) for hour, *values in read} == expected


# The trace-count rollup and its view body as schema 012 creates them, without
# the retention TTL schema 020 removes.
_TRACE_COUNT_ROLLUP_DDL = """
CREATE TABLE trace_count_rollup (
    project_id UUID,
    hour DateTime('UTC'),
    uniq_traces_state AggregateFunction(uniqExact, String)
) ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(hour)
ORDER BY (project_id, hour)
"""

_TRACE_COUNT_ROLLUP_MV_DDL = """
CREATE MATERIALIZED VIEW trace_count_rollup_mv
TO trace_count_rollup
AS
SELECT
    project_id,
    toStartOfHour(start_time) AS hour,
    uniqExactState(trace_id) AS uniq_traces_state
FROM spans
WHERE is_deleted = 0
  AND (parent_span_id = '' OR parent_span_id IS NULL)
GROUP BY project_id, hour
"""


@pytest.fixture()
def ch_trace_rollup_client(ch_client):
    """``ch_client`` plus the trace-count rollup, created before any insert."""

    ch_client.execute(_TRACE_COUNT_ROLLUP_DDL)
    ch_client.execute(_TRACE_COUNT_ROLLUP_MV_DDL)
    try:
        yield ch_client
    finally:
        ch_client.execute("DROP TABLE IF EXISTS trace_count_rollup_mv SYNC")
        ch_client.execute("DROP TABLE IF EXISTS trace_count_rollup SYNC")


class _LiveAnalyticsWithTraceCounts(_LiveAnalytics):
    """Keep forcing the projection on the span statement only.

    The trace-count statement reads its own rollup table and raw root spans;
    no projection answers it, so forcing one would refuse it. Each statement's
    rows are kept so the two sources' windows can be compared.
    """

    def __init__(self, client: Client):
        super().__init__(client)
        self.results: list[tuple[str, list[dict]]] = []

    def _forces_projection(self, query):
        return (
            super()._forces_projection(query) and "FROM trace_count_rollup" not in query
        )

    def execute_ch_query(self, query, params, *, timeout_ms, settings):
        result = super().execute_ch_query(
            query, params, timeout_ms=timeout_ms, settings=settings
        )
        self.results.append((query, result.data))
        return result


def test_dashboard_trace_count_covers_the_same_window_as_span_count(
    ch_trace_rollup_client, monkeypatch
):
    """Trace count is exact on ``[start, end)``, like the span metrics beside it.

    Whole hours come from the rollup and the partial first and last hours from
    raw root spans, so a trace whose root starts inside a partial edge hour is
    counted and one whose root starts outside it is not.
    """

    client = ch_trace_rollup_client
    # Recent, so the window sits well inside any dashboard horizon.
    base = _fixture_hour() - timedelta(days=1)

    def at(hour, minute=0, second=0):
        return base + timedelta(hours=hour, minutes=minute, seconds=second)

    start, end = at(0, 15), at(4, 15)
    # (trace id, span id, parent span id, start time, is_deleted)
    rows = [
        ("before", "before", "", at(0, 10), 0),  # root before the window
        ("first", "first", "", at(0, 20), 0),  # roots inside the partial first hour
        ("first-2", "first-2", "", at(0, 45), 0),
        ("child", "child-root", "", at(0, 5), 0),  # root before the window ...
        ("child", "child-span", "child-root", at(0, 30), 0),  # ... child inside it
        ("h1", "h1", "", at(1, 30), 0),
        ("h2", "h2", "", at(2), 0),
        ("h3", "h3", "", at(3, 59, 59), 0),
        ("deleted", "deleted", "", at(4, 5), 1),  # a root only as a tombstone
        ("last", "last", "", at(4, 10), 0),  # root inside the partial last hour
        ("after", "after", "", at(4, 20), 0),  # root after the window
    ]
    client.execute(
        "INSERT INTO spans (project_id, start_time, trace_id, id, parent_span_id,"
        " cost, is_deleted, _version) VALUES",
        [
            (uuid.UUID(PROJECT_ID), moment, trace, span, parent, 1.0, deleted, 1)
            for trace, span, parent, moment, deleted in rows
        ],
    )

    def _hour(moment):
        return moment.replace(minute=0, second=0, microsecond=0)

    # Span states count every physical row in the window, tombstones included.
    expected_spans = _hour_counts([row[3] for row in rows], start, end)
    # Trace counts follow the rollup's view body: live roots only.
    root_traces: dict = {}
    for trace_id, _span_id, parent, moment, deleted in rows:
        if start <= moment < end and parent == "" and deleted == 0:
            root_traces.setdefault(_hour(moment), set()).add(trace_id)
    expected_traces = {hour: len(ids) for hour, ids in root_traces.items()}
    assert expected_spans == {at(0): 3, at(1): 1, at(2): 1, at(3): 1, at(4): 2}
    assert expected_traces == {at(0): 2, at(1): 1, at(2): 1, at(3): 1, at(4): 1}

    analytics = _LiveAnalyticsWithTraceCounts(client)
    monkeypatch.setattr(dashboard_view, "V2AnalyticsQueryService", lambda: analytics)
    result = _read_dashboard_rollup_fast_path(
        {
            "project_ids": [PROJECT_ID],
            "time_range": {
                "custom_start": start.isoformat(),
                "custom_end": end.isoformat(),
            },
            "granularity": "hour",
            "metrics": [
                {
                    "id": metric_id,
                    "name": metric_id,
                    "type": "system_metric",
                    "source": "traces",
                    "aggregation": aggregation,
                    "filters": [],
                }
                for metric_id, aggregation in (
                    ("span_count", "count"),
                    ("trace_count", "count_distinct"),
                )
            ],
            "filters": [],
            "breakdowns": [],
        }
    )

    assert result["query_status"] == "complete", result
    assert len(analytics.results) == 2
    by_source = {
        "traces" if "FROM trace_count_rollup" in query else "spans": data
        for query, data in analytics.results
    }
    span_by_hour = {
        _utc(row["time_bucket"]): int(row["metric_0"]) for row in by_source["spans"]
    }
    trace_by_hour = {
        _utc(row["time_bucket"]): int(row["metric_1"]) for row in by_source["traces"]
    }
    assert span_by_hour == expected_spans
    assert trace_by_hour == expected_traces
    # Both sources of the widget cover the same hours of the same window.
    assert set(trace_by_hour) == set(span_by_hour)

    span_count, trace_count = result["metrics"]
    assert int(_widget_total(span_count)) == sum(expected_spans.values())
    assert int(_widget_total(trace_count)) == sum(expected_traces.values())
    assert trace_count["query_exact"] is False


def _widget_config() -> dict:
    return {
        "project_ids": [PROJECT_ID],
        "time_range": {"preset": "30D"},
        "granularity": "day",
        "metrics": [
            {
                "id": metric_id,
                "name": metric_id,
                "type": "system_metric",
                "source": "traces",
                "aggregation": aggregation,
                "filters": [],
            }
            for metric_id, aggregation in (("span_count", "count"), ("cost", "sum"))
        ],
        "filters": [],
        "breakdowns": [],
    }


def _widget_total(metric: dict) -> float:
    total = 0.0
    for series in metric.get("series", []):
        for point in series.get("data", []):
            total += float(point.get("value") or 0)
    return total


@pytest.mark.parametrize("scenario_name", sorted(_SCENARIOS))
def test_unfiltered_dashboard_claims_exact_only_on_latest_live_numbers(
    ch_client, monkeypatch, scenario_name
):
    scenario = _SCENARIOS[scenario_name]
    hour = _fixture_hour()
    _load(ch_client, scenario, hour)
    oracle = _latest_live(ch_client)
    assert oracle == scenario["latest_live"]

    analytics = _LiveAnalytics(ch_client)
    monkeypatch.setattr(dashboard_view, "V2AnalyticsQueryService", lambda: analytics)
    result = _read_dashboard_rollup_fast_path(_widget_config())

    assert result["query_status"] == "complete", result
    assert len(analytics.queries) == 1
    span_count, cost = result["metrics"]
    product = (int(_widget_total(span_count)), _widget_total(cost))
    expected_count, expected_cost = scenario["product"]
    assert product[0] == expected_count
    assert product[1] == pytest.approx(expected_cost)

    for metric, product_value, oracle_value in (
        (span_count, product[0], oracle[0]),
        (cost, product[1], oracle[1]),
    ):
        if metric["query_exact"]:
            assert product_value == pytest.approx(oracle_value), (
                f"{metric['name']} published query_exact=true for"
                f" {product_value}, but the latest-live answer is {oracle_value}"
            )
    if result["query_exact"]:
        assert product == pytest.approx(oracle), (
            f"the widget payload published query_exact=true for {product},"
            f" but the latest-live answer is {oracle}"
        )
