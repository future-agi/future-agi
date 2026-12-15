"""Daily cost historical stats and rolling daily threshold preview parity.

Verifies:
1. ``build_historical_stats_query`` supports ``DAILY_COST`` with calendar-day
   bucketing, non-zero cost guards, empty/zero-bucket handling, and end-to-end
   ``PERCENTAGE_CHANGE`` evaluation.
2. ``get_threshold_preview`` uses a single ClickHouse rolling-window query for
   ``DAILY_COST`` and ``DAILY_TOKENS_SPENT`` across hourly, multi-hour, and
   sub-hourly frequencies, matching per-bucket ``build_metric_value_query``
   results including gaps, filters, empty windows, and non-dividing frequency
   fallbacks.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

import pytest
from clickhouse_driver.util.escape import escape_params

from tracer.models.monitor import (
    AlertTypeChoices,
    ComparisonOperatorChoices,
    MonitorMetricTypeChoices,
    ThresholdCalculationMethodChoices,
)
from tracer.services.clickhouse.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilder,
)
from tracer.services.clickhouse.v2.query_builders.monitor_metrics import (
    MonitorMetricsQueryBuilderV2,
)
from tracer.utils import monitor as monitor_utils
from tracer.utils import monitor_preview

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
OTHER_PROJECT_ID = "22222222-2222-4222-8222-222222222222"
START = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
END = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)

_UTC_CONTEXT = SimpleNamespace(server_info=SimpleNamespace(get_timezone=lambda: "UTC"))


class _ChdbAnalyticsService:
    """Embedded ClickHouse executor backed by chdb for real SQL execution tests."""

    supports_per_query_read_settings = True

    def __init__(self, session: Any) -> None:
        self._session = session
        self.queries: list[tuple[str, dict[str, Any]]] = []

    @property
    def query_count(self) -> int:
        return len(self.queries)

    def execute_ch_query(
        self,
        query: str,
        params: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        server_execution_cap_ms: int | None = None,
        settings: dict[str, Any] | None = None,
    ) -> SimpleNamespace:
        self.queries.append((query, dict(params or {})))
        rendered = query
        if params:
            rendered = rendered % escape_params(params, _UTC_CONTEXT)
        if settings:
            extra_parts = []
            for key, val in settings.items():
                if key in ("max_result_rows", "result_overflow_mode", "max_threads"):
                    lit = f"'{val}'" if isinstance(val, str) else str(val)
                    extra_parts.append(f"{key} = {lit}")
            if extra_parts:
                last_line = rendered.strip().rsplit("\n", 1)[-1].upper()
                if "SETTINGS " in last_line:
                    rendered = f"{rendered.rstrip()}, " + ", ".join(extra_parts)
                else:
                    rendered = f"{rendered}\nSETTINGS " + ", ".join(extra_parts)
        raw = str(self._session.query(rendered, "JSONEachRow"))
        rows = [json.loads(line) for line in raw.splitlines() if line]
        return SimpleNamespace(data=rows, row_count=len(rows))


@contextmanager
def _chdb_session(tmp_path: Any, name: str):
    chdb_session = pytest.importorskip("chdb.session")
    session = chdb_session.Session(str(tmp_path / name))
    session.query("SET output_format_json_quote_64bit_integers = 0")
    try:
        yield session
    finally:
        session.close()


def _create_v2_spans(session: Any) -> None:
    session.query(
        """
        CREATE TABLE spans (
            project_id UUID,
            start_time DateTime64(6, 'UTC'),
            created_at DateTime64(6, 'UTC'),
            is_deleted UInt8 DEFAULT 0,
            observation_type LowCardinality(String) DEFAULT 'llm',
            attrs_string Map(LowCardinality(String), String),
            attributes_extra String DEFAULT '{}',
            total_tokens Int32 DEFAULT 0,
            cost Float64 DEFAULT 0
        ) ENGINE = MergeTree()
        ORDER BY (project_id, observation_type, toStartOfHour(start_time))
        """
    )


def _create_v1_spans(session: Any) -> None:
    session.query(
        """
        CREATE TABLE spans (
            project_id UUID,
            start_time Nullable(DateTime64(3)),
            created_at DateTime64(3),
            is_deleted UInt8 DEFAULT 0,
            observation_type LowCardinality(String) DEFAULT 'llm',
            total_tokens Nullable(Int32),
            cost Nullable(Float64)
        ) ENGINE = MergeTree()
        ORDER BY (project_id, created_at)
        """
    )


def _ch_map(attrs: dict[str, str]) -> str:
    items = ", ".join(f"'{k}': '{v}'" for k, v in attrs.items())
    return "{" + items + "}"


def _seed_preview_spans(session: Any) -> None:
    rows = [
        # Lower boundary of 7-day read window (Dec 6 12:00Z)
        (
            PROJECT_ID,
            "2026-12-06 12:00:00.000000",
            "2026-12-06 12:00:01",
            0,
            "llm",
            {"env": "prod"},
            100,
            1.5,
        ),
        # Second span in same hour
        (
            PROJECT_ID,
            "2026-12-06 12:45:30.000000",
            "2026-12-06 12:45:31",
            0,
            "llm",
            {"env": "prod"},
            50,
            2.25,
        ),
        # Soft-deleted span (must be ignored)
        (
            PROJECT_ID,
            "2026-12-06 12:50:00.000000",
            "2026-12-06 12:50:01",
            1,
            "llm",
            {"env": "prod"},
            999,
            99.0,
        ),
        # Tool span with different attribute (tests filters)
        (
            PROJECT_ID,
            "2026-12-06 15:10:00.000000",
            "2026-12-06 15:10:01",
            0,
            "tool",
            {"env": "staging"},
            40,
            0.5,
        ),
        # Zero-cost / zero-token span during gap (must not turn NULL into 0)
        (
            PROJECT_ID,
            "2026-12-07 15:00:00.000000",
            "2026-12-07 15:00:01",
            0,
            "llm",
            {"env": "prod"},
            0,
            0.0,
        ),
        # Multi-day gap, then exact day boundary
        (
            PROJECT_ID,
            "2026-12-10 00:00:00.000000",
            "2026-12-10 00:00:01",
            0,
            "llm",
            {"env": "prod"},
            250,
            5.0,
        ),
        # Sub-hourly spans near 5-min boundaries
        (
            PROJECT_ID,
            "2026-12-12 00:04:59.000000",
            "2026-12-12 00:05:00",
            0,
            "llm",
            {"env": "prod"},
            10,
            0.1,
        ),
        (
            PROJECT_ID,
            "2026-12-12 00:05:00.000000",
            "2026-12-12 00:05:01",
            0,
            "llm",
            {"env": "prod"},
            20,
            0.2,
        ),
        (
            PROJECT_ID,
            "2026-12-12 22:00:00.000000",
            "2026-12-12 22:00:01",
            0,
            "llm",
            {"env": "prod"},
            30,
            0.3,
        ),
        (
            PROJECT_ID,
            "2026-12-13 11:59:59.000000",
            "2026-12-13 11:59:59",
            0,
            "llm",
            {"env": "prod"},
            70,
            0.7,
        ),
        # Exactly at end boundary (Dec 13 12:00Z) - excluded by half-open < end
        (
            PROJECT_ID,
            "2026-12-13 12:00:00.000000",
            "2026-12-13 12:00:01",
            0,
            "llm",
            {"env": "prod"},
            500,
            50.0,
        ),
        # Other project span (must be excluded)
        (
            OTHER_PROJECT_ID,
            "2026-12-13 10:00:00.000000",
            "2026-12-13 10:00:01",
            0,
            "llm",
            {"env": "prod"},
            800,
            80.0,
        ),
    ]
    values = ", ".join(
        f"('{pid}', '{st}', '{ca}', {deleted}, '{obs}', "
        f"{_ch_map(attrs)}, '{{}}', {tokens}, {cost})"
        for pid, st, ca, deleted, obs, attrs, tokens, cost in rows
    )
    session.query(f"INSERT INTO spans VALUES {values}")


def _make_monitor(
    *,
    metric_type: str = MonitorMetricTypeChoices.DAILY_COST,
    frequency: int = 60,
    threshold_type: str = ThresholdCalculationMethodChoices.STATIC,
    operator: str = ComparisonOperatorChoices.GREATER_THAN,
    critical: float | None = 3.0,
    warning: float | None = 1.0,
    auto_window: int = 2880,
    filters: dict[str, Any] | None = None,
    project_id: str = PROJECT_ID,
) -> SimpleNamespace:
    return SimpleNamespace(
        id="33333333-3333-4333-8333-333333333333",
        name="Daily cost monitor",
        project_id=project_id,
        project=SimpleNamespace(name="Demo Project"),
        metric_type=metric_type,
        metric=None,
        alert_frequency=frequency,
        threshold_type=threshold_type,
        threshold_operator=operator,
        critical_threshold_value=critical,
        warning_threshold_value=warning,
        auto_threshold_time_window=auto_window,
        threshold_metric_value=None,
        filters=filters or {},
    )


def _oracle_daily_series(
    analytics: _ChdbAnalyticsService,
    builder: MonitorMetricsQueryBuilder,
    metric_type: str,
    now: datetime,
    frequency: int,
) -> dict[datetime, float | None]:
    seconds = frequency * 60
    end = datetime.fromtimestamp(int(now.timestamp()) // seconds * seconds, tz=UTC)
    read_start = end - timedelta(days=monitor_preview.MAX_PREVIEW_DAYS)
    count = min(
        monitor_preview.MAX_PREVIEW_BUCKETS,
        monitor_preview._PREVIEW_MINUTES // frequency,
    )
    start = end - timedelta(seconds=count * seconds)
    expected: dict[datetime, float | None] = {}
    for index in range(count):
        timestamp = start + timedelta(seconds=index * seconds)
        bucket_end = timestamp + timedelta(seconds=seconds)
        metric_start = bucket_end - timedelta(days=1)
        if metric_start < read_start:
            continue
        query, params = builder.build_metric_value_query(
            metric_type, metric_start, bucket_end
        )
        data = analytics.execute_ch_query(query, params).data
        expected[timestamp] = data[0].get("value") if data else None
    return expected


# ---------------------------------------------------------------------------
# 1. DAILY_COST build_historical_stats_query + PERCENTAGE_CHANGE evaluation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "builder_cls,expect_settings",
    [
        (MonitorMetricsQueryBuilder, False),
        (MonitorMetricsQueryBuilderV2, True),
    ],
)
def test_daily_cost_historical_stats_query_uses_daily_cost_buckets(
    builder_cls: type[MonitorMetricsQueryBuilder],
    expect_settings: bool,
) -> None:
    sql, params = builder_cls(project_id=PROJECT_ID).build_historical_stats_query(
        MonitorMetricTypeChoices.DAILY_COST,
        START,
        END,
        interval_kind="day",
    )
    assert "SELECT NULL AS mean, NULL AS stddev" not in sql
    assert "toStartOfDay(start_time) AS bucket_ts" in sql
    assert "countIf(cost != 0)" in sql
    assert "sum(toFloat64(cost))" in sql
    assert "stddevSamp(bucket_value)" in sql
    assert "coalesce(ifNotFinite(avg(bucket_value), 0), 0) AS mean" in sql
    assert params["project_id"] == PROJECT_ID
    if expect_settings:
        assert "SETTINGS" in sql


@pytest.mark.parametrize(
    "variant,create_fn,builder_cls",
    [
        ("v1", _create_v1_spans, MonitorMetricsQueryBuilder),
        ("v2", _create_v2_spans, MonitorMetricsQueryBuilderV2),
    ],
)
def test_daily_cost_historical_stats_executes_in_chdb(
    tmp_path: Any,
    variant: str,
    create_fn: Any,
    builder_cls: type[MonitorMetricsQueryBuilder],
) -> None:
    with _chdb_session(tmp_path, f"hist_{variant}") as session:
        create_fn(session)
        analytics = _ChdbAnalyticsService(session)
        builder = builder_cls(project_id=PROJECT_ID)

        # Empty window collapses to (0, 0), matching token spend metrics.
        q, p = builder.build_historical_stats_query(
            MonitorMetricTypeChoices.DAILY_COST, START, END, interval_kind="day"
        )
        row = analytics.execute_ch_query(q, p).data[0]
        assert row["mean"] == pytest.approx(0.0)
        assert row["stddev"] == pytest.approx(0.0)

        # Zero-cost / NULL-cost spans only still collapse to (0, 0).
        if variant == "v1":
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-02 04:00:00.000', '2026-12-02 04:00:01', 0, 'llm', NULL, NULL), "
                f"('{PROJECT_ID}', '2026-12-03 04:00:00.000', '2026-12-03 04:00:01', 0, 'llm', 0, 0.0)"
            )
        else:
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-02 04:00:00.000000', '2026-12-02 04:00:01', 0, 'llm', {{}}, '{{}}', 0, 0.0), "
                f"('{PROJECT_ID}', '2026-12-03 04:00:00.000000', '2026-12-03 04:00:01', 0, 'llm', {{}}, '{{}}', 0, 0.0)"
            )
        row = analytics.execute_ch_query(q, p).data[0]
        assert row["mean"] == pytest.approx(0.0)
        assert row["stddev"] == pytest.approx(0.0)

        # Single active day -> (12.5, 0.0); zero/NULL-cost days excluded from mean.
        if variant == "v1":
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-04 08:00:00.000', '2026-12-04 08:00:01', 0, 'llm', 100, 5.0), "
                f"('{PROJECT_ID}', '2026-12-04 16:00:00.000', '2026-12-04 16:00:01', 0, 'llm', 150, 7.5)"
            )
        else:
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-04 08:00:00.000000', '2026-12-04 08:00:01', 0, 'llm', {{}}, '{{}}', 100, 5.0), "
                f"('{PROJECT_ID}', '2026-12-04 16:00:00.000000', '2026-12-04 16:00:01', 0, 'llm', {{}}, '{{}}', 150, 7.5)"
            )
        row = analytics.execute_ch_query(q, p).data[0]
        assert row["mean"] == pytest.approx(12.5)
        assert row["stddev"] == pytest.approx(0.0)

        # Three active days [12.5, 22.5, 32.5] + deleted span -> mean 22.5, sample stddev 10.0.
        if variant == "v1":
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-05 10:00:00.000', '2026-12-05 10:00:01', 0, 'llm', 200, 22.5), "
                f"('{PROJECT_ID}', '2026-12-06 10:00:00.000', '2026-12-06 10:00:01', 0, 'llm', 300, 32.5), "
                f"('{PROJECT_ID}', '2026-12-06 12:00:00.000', '2026-12-06 12:00:01', 1, 'llm', 999, 999.0)"
            )
        else:
            session.query(
                f"INSERT INTO spans VALUES "
                f"('{PROJECT_ID}', '2026-12-05 10:00:00.000000', '2026-12-05 10:00:01', 0, 'llm', {{}}, '{{}}', 200, 22.5), "
                f"('{PROJECT_ID}', '2026-12-06 10:00:00.000000', '2026-12-06 10:00:01', 0, 'llm', {{}}, '{{}}', 300, 32.5), "
                f"('{PROJECT_ID}', '2026-12-06 12:00:00.000000', '2026-12-06 12:00:01', 1, 'llm', {{}}, '{{}}', 999, 999.0)"
            )
        row = analytics.execute_ch_query(q, p).data[0]
        assert row["mean"] == pytest.approx(22.5)
        assert row["stddev"] == pytest.approx(10.0)


def test_daily_cost_percentage_change_evaluator_triggers_alert(tmp_path: Any) -> None:
    with _chdb_session(tmp_path, "eval_pct_daily_cost") as session:
        _create_v2_spans(session)
        # Historical 5-day window ending Dec 10 11:00Z: daily totals [10.0, 20.0, 30.0] -> mean=20.0.
        # Current trailing 24h ending Dec 10 12:00Z: 45.0 (> 20.0 * 1.5 = 30.0 -> critical).
        session.query(
            f"""
            INSERT INTO spans VALUES
                ('{PROJECT_ID}', '2026-12-06 10:00:00.000000', '2026-12-06 10:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-07 10:00:00.000000', '2026-12-07 10:00:01', 0, 'llm', {{}}, '{{}}', 200, 20.0),
                ('{PROJECT_ID}', '2026-12-08 10:00:00.000000', '2026-12-08 10:00:01', 0, 'llm', {{}}, '{{}}', 300, 30.0),
                ('{PROJECT_ID}', '2026-12-10 11:30:00.000000', '2026-12-10 11:30:01', 0, 'llm', {{}}, '{{}}', 450, 45.0)
            """
        )
        analytics = _ChdbAnalyticsService(session)
        builder = MonitorMetricsQueryBuilderV2(project_id=PROJECT_ID)
        monitor = _make_monitor(
            metric_type=MonitorMetricTypeChoices.DAILY_COST,
            frequency=60,
            threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
            operator=ComparisonOperatorChoices.GREATER_THAN,
            critical=50.0,
            warning=25.0,
            auto_window=5 * 1440,
        )
        now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

        with (
            mock.patch.object(
                monitor_utils, "AnalyticsQueryService", return_value=analytics
            ),
            mock.patch.object(
                monitor_utils, "build_monitor_ch_builder", return_value=builder
            ),
            mock.patch.object(monitor_utils, "_handle_alert_trigger") as trigger_mock,
        ):
            monitor_utils._process_monitor(monitor, now)

        trigger_mock.assert_called_once()
        call_args = trigger_mock.call_args
        assert call_args.args[2] == AlertTypeChoices.CRITICAL
        assert call_args.kwargs["current_value"] == pytest.approx(45.0)
        assert call_args.kwargs["threshold_value"] == pytest.approx(30.0)

        # Higher threshold (200% -> 60.0) must not alert when current spend is 45.0.
        quiet_monitor = _make_monitor(
            metric_type=MonitorMetricTypeChoices.DAILY_COST,
            frequency=60,
            threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
            operator=ComparisonOperatorChoices.GREATER_THAN,
            critical=200.0,
            warning=150.0,
            auto_window=5 * 1440,
        )
        with (
            mock.patch.object(
                monitor_utils, "AnalyticsQueryService", return_value=analytics
            ),
            mock.patch.object(
                monitor_utils, "build_monitor_ch_builder", return_value=builder
            ),
            mock.patch.object(monitor_utils, "_handle_alert_trigger") as quiet_mock,
        ):
            monitor_utils._process_monitor(quiet_monitor, now)

        quiet_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 2. Single-query rolling daily preview (DAILY_COST and DAILY_TOKENS_SPENT)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "metric_type,critical,warning",
    [
        (MonitorMetricTypeChoices.DAILY_COST, 3.0, 0.5),
        (MonitorMetricTypeChoices.DAILY_TOKENS_SPENT, 200.0, 50.0),
    ],
)
@pytest.mark.parametrize("frequency", [5, 15, 30, 60, 120, 1440])
def test_threshold_preview_daily_metrics_single_query_matches_oracle(
    tmp_path: Any,
    metric_type: str,
    critical: float,
    warning: float,
    frequency: int,
) -> None:
    with _chdb_session(tmp_path, f"preview_{metric_type}_{frequency}") as session:
        _create_v2_spans(session)
        _seed_preview_spans(session)

        now = datetime(2026, 12, 13, 12, 34, 56, tzinfo=UTC)
        builder = MonitorMetricsQueryBuilderV2(project_id=PROJECT_ID)
        oracle_analytics = _ChdbAnalyticsService(session)
        expected_by_ts = _oracle_daily_series(
            oracle_analytics, builder, metric_type, now, frequency
        )

        preview_analytics = _ChdbAnalyticsService(session)
        monitor = _make_monitor(
            metric_type=metric_type,
            frequency=frequency,
            threshold_type=ThresholdCalculationMethodChoices.STATIC,
            operator=ComparisonOperatorChoices.GREATER_THAN,
            critical=critical,
            warning=warning,
        )

        with (
            mock.patch.object(
                monitor_preview, "AnalyticsQueryService", return_value=preview_analytics
            ),
            mock.patch.object(
                monitor_preview, "_build_monitor_graph_ch_builder", return_value=builder
            ),
        ):
            result = monitor_preview.get_threshold_preview(monitor, now=now)

        assert preview_analytics.query_count == 1
        emitted_sql = preview_analytics.queries[0][0]
        assert "WINDOW w AS (ORDER BY toUnixTimestamp(" in emitted_sql
        if frequency >= 60:
            assert "RANGE BETWEEN 82800 PRECEDING AND CURRENT ROW" in emitted_sql

        assert result["bucket_count"] == len(expected_by_ts)
        actual_by_ts = {
            datetime.fromisoformat(point["timestamp"]): point["value"]
            for point in result["series"]
        }
        assert list(actual_by_ts.keys()) == sorted(expected_by_ts.keys())
        for ts, expected_val in expected_by_ts.items():
            actual_val = actual_by_ts[ts]
            if expected_val is None:
                assert actual_val is None, f"expected None at {ts}, got {actual_val}"
            else:
                assert actual_val == pytest.approx(expected_val), f"mismatch at {ts}"

        expected_evaluated = sum(
            1 for val in expected_by_ts.values() if val is not None
        )
        assert result["evaluated_count"] == expected_evaluated


def test_threshold_preview_daily_cost_filters_and_empty_window(tmp_path: Any) -> None:
    with _chdb_session(tmp_path, "preview_filters_empty") as session:
        _create_v2_spans(session)
        _seed_preview_spans(session)
        now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

        # Filtered preview: only observation_type=llm AND attrs_string[env]=prod.
        filters = {
            "observation_type": "llm",
            "span_attributes_filters": [
                {
                    "column_id": "env",
                    "filter_config": {
                        "col_type": "SPAN_ATTRIBUTE",
                        "filter_type": "text",
                        "filter_op": "equals",
                        "filter_value": "prod",
                    },
                }
            ],
        }
        builder = MonitorMetricsQueryBuilderV2(project_id=PROJECT_ID, filters=filters)
        oracle_by_ts = _oracle_daily_series(
            _ChdbAnalyticsService(session),
            builder,
            MonitorMetricTypeChoices.DAILY_COST,
            now,
            60,
        )
        preview_analytics = _ChdbAnalyticsService(session)
        monitor = _make_monitor(
            metric_type=MonitorMetricTypeChoices.DAILY_COST,
            frequency=60,
            filters=filters,
            critical=3.0,
            warning=1.0,
        )
        with (
            mock.patch.object(
                monitor_preview, "AnalyticsQueryService", return_value=preview_analytics
            ),
            mock.patch.object(
                monitor_preview, "_build_monitor_graph_ch_builder", return_value=builder
            ),
        ):
            filtered_result = monitor_preview.get_threshold_preview(monitor, now=now)

        assert preview_analytics.query_count == 1
        assert filtered_result["bucket_count"] == 145
        # Verify the tool/staging span (cost 0.5 at Dec 6 15:10) was excluded.
        dec7_14 = datetime(2026, 12, 7, 14, 0, tzinfo=UTC)
        by_ts = {
            datetime.fromisoformat(p["timestamp"]): p["value"]
            for p in filtered_result["series"]
        }
        assert by_ts[dec7_14] is None
        assert oracle_by_ts[dec7_14] is None
        for ts, expected_val in oracle_by_ts.items():
            if expected_val is None:
                assert by_ts[ts] is None
            else:
                assert by_ts[ts] == pytest.approx(expected_val)

        # Completely empty project returns 145 NULL / insufficient_data buckets in 1 query.
        empty_project = "99999999-9999-4999-8999-999999999999"
        empty_builder = MonitorMetricsQueryBuilderV2(project_id=empty_project)
        empty_analytics = _ChdbAnalyticsService(session)
        empty_monitor = _make_monitor(project_id=empty_project, frequency=60)
        with (
            mock.patch.object(
                monitor_preview, "AnalyticsQueryService", return_value=empty_analytics
            ),
            mock.patch.object(
                monitor_preview,
                "_build_monitor_graph_ch_builder",
                return_value=empty_builder,
            ),
        ):
            empty_result = monitor_preview.get_threshold_preview(empty_monitor, now=now)

        assert empty_analytics.query_count == 1
        assert empty_result["bucket_count"] == 145
        assert empty_result["evaluated_count"] == 0
        assert empty_result["fire_count"] == 0
        assert all(
            p["value"] is None and p["status"] == "insufficient_data"
            for p in empty_result["series"]
        )


def test_threshold_preview_daily_cost_non_dividing_frequency_falls_back(
    tmp_path: Any,
) -> None:
    with _chdb_session(tmp_path, "preview_fallback_7m") as session:
        _create_v2_spans(session)
        _seed_preview_spans(session)

        now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
        builder = MonitorMetricsQueryBuilderV2(project_id=PROJECT_ID)
        # 7 minutes (420s): neither hourly-aligned nor a divisor of 86400s.
        oracle_by_ts = _oracle_daily_series(
            _ChdbAnalyticsService(session),
            builder,
            MonitorMetricTypeChoices.DAILY_COST,
            now,
            7,
        )
        preview_analytics = _ChdbAnalyticsService(session)
        monitor = _make_monitor(
            metric_type=MonitorMetricTypeChoices.DAILY_COST,
            frequency=7,
            critical=0.8,
            warning=0.4,
        )
        with (
            mock.patch.object(
                monitor_preview, "AnalyticsQueryService", return_value=preview_analytics
            ),
            mock.patch.object(
                monitor_preview, "_build_monitor_graph_ch_builder", return_value=builder
            ),
        ):
            result = monitor_preview.get_threshold_preview(monitor, now=now)

        assert preview_analytics.query_count == len(oracle_by_ts)
        actual_by_ts = {
            datetime.fromisoformat(p["timestamp"]): p["value"] for p in result["series"]
        }
        assert list(actual_by_ts.keys()) == sorted(oracle_by_ts.keys())
        for ts, expected_val in oracle_by_ts.items():
            if expected_val is None:
                assert actual_by_ts[ts] is None
            else:
                assert actual_by_ts[ts] == pytest.approx(expected_val)


def test_threshold_preview_daily_cost_percentage_change_evaluates_bands(
    tmp_path: Any,
) -> None:
    with _chdb_session(tmp_path, "preview_pct_daily_cost") as session:
        _create_v2_spans(session)
        # Days Dec 6..Dec 11 steady at $10/day; Dec 12 spikes to $30/day (> 10 * 1.5 = $15).
        session.query(
            f"""
            INSERT INTO spans VALUES
                ('{PROJECT_ID}', '2026-12-06 12:00:00.000000', '2026-12-06 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-07 12:00:00.000000', '2026-12-07 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-08 12:00:00.000000', '2026-12-08 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-09 12:00:00.000000', '2026-12-09 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-10 12:00:00.000000', '2026-12-10 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-11 12:00:00.000000', '2026-12-11 12:00:01', 0, 'llm', {{}}, '{{}}', 100, 10.0),
                ('{PROJECT_ID}', '2026-12-12 12:00:00.000000', '2026-12-12 12:00:01', 0, 'llm', {{}}, '{{}}', 300, 30.0)
            """
        )
        now = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
        builder = MonitorMetricsQueryBuilderV2(project_id=PROJECT_ID)
        analytics = _ChdbAnalyticsService(session)
        monitor = _make_monitor(
            metric_type=MonitorMetricTypeChoices.DAILY_COST,
            frequency=1440,
            threshold_type=ThresholdCalculationMethodChoices.PERCENTAGE_CHANGE,
            operator=ComparisonOperatorChoices.GREATER_THAN,
            critical=50.0,
            warning=25.0,
            auto_window=2 * 1440,
        )
        with (
            mock.patch.object(
                monitor_preview, "AnalyticsQueryService", return_value=analytics
            ),
            mock.patch.object(
                monitor_preview, "_build_monitor_graph_ch_builder", return_value=builder
            ),
        ):
            result = monitor_preview.get_threshold_preview(monitor, now=now)

        assert result["bucket_count"] == 7
        assert result["evaluated_count"] > 0
        assert result["fire_count"] == 1
        assert result["fired_buckets"][0]["status"] == "critical"
        assert result["fired_buckets"][0]["value"] == pytest.approx(30.0)
        assert result["fired_buckets"][0]["critical_threshold"] == pytest.approx(15.0)
