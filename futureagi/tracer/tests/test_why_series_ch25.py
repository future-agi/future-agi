"""The series statements run on a real ClickHouse: system metrics over the
spans hourly aggregate states, for the project and window only, in hour and
day buckets; eval metrics over the eval logger, newest version of each row,
live rows only, with both versions of a row stored."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import why_series
from tracer.tests.test_why_events_ch25 import H0, OTHER, PROJECT, SPANS_DDL

pytestmark = pytest.mark.integration

CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c1")
OTHER_CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c2")
SCORE_CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c3")
TRACE = uuid.UUID("00000000-0000-4000-8000-0000000000d1")

# The columns the eval statement reads, with the legacy table's engine, sort
# key (not led by the config) and config bloom index.
EVAL_DDL = """
CREATE TABLE tracer_eval_logger (
    id UUID,
    trace_id UUID,
    custom_eval_config_id UUID,
    output_bool Nullable(UInt8),
    output_float Nullable(Float64),
    output_str Nullable(String),
    error UInt8 DEFAULT 0,
    status LowCardinality(String) DEFAULT 'completed',
    deleted UInt8 DEFAULT 0,
    created_at DateTime64(6, 'UTC'),
    _peerdb_is_deleted UInt8 DEFAULT 0,
    _peerdb_version Int64,
    INDEX idx_custom_eval_config_id custom_eval_config_id
        TYPE bloom_filter GRANULARITY 1
) ENGINE = ReplacingMergeTree(_peerdb_version)
PARTITION BY toYYYYMM(created_at)
ORDER BY (trace_id, custom_eval_config_id, id)
"""


def eval_row(
    n,
    at,
    passed,
    *,
    version=1,
    error=0,
    deleted=0,
    config=CONFIG,
    score=None,
    status="completed",
):
    row_id = uuid.UUID(int=n)
    return (row_id, TRACE, config, passed, score, error, status, deleted, at, version)


EVAL_ROWS = [
    # Passed, then re-run and failed: only the newest version counts.
    eval_row(1, H0, 1),
    eval_row(1, H0, 0, version=2),
    eval_row(2, H0 + timedelta(minutes=10), 1),
    # Errored: a unit of traffic, but not in the pass rate.
    eval_row(3, H0 + timedelta(minutes=20), None, error=1),
    # Live, then deleted: the older live version never comes back.
    eval_row(4, H0 + timedelta(minutes=30), 1),
    eval_row(4, H0 + timedelta(minutes=30), 1, version=2, deleted=1),
    eval_row(5, H0, 1, config=OTHER_CONFIG),
    eval_row(6, H0 + timedelta(hours=1), 1),
    eval_row(7, H0 - timedelta(days=2), 0),
    # An hour with only an errored row has traffic but no pass rate.
    eval_row(8, H0 + timedelta(hours=2), None, error=1),
    # Not completed, so traffic but not in the pass rate, even with a pass/fail
    # value set: errored, still running, or errored by status.
    eval_row(9, H0 + timedelta(hours=3), 0, error=1),
    eval_row(10, H0 + timedelta(hours=3, minutes=5), 1, status="running"),
    eval_row(11, H0 + timedelta(hours=3, minutes=10), 1, status="errored"),
    # Completed and failed, then re-run and errored: the newest version is not
    # completed, so the older completed one does not come back either.
    eval_row(12, H0 + timedelta(hours=3, minutes=15), 0),
    eval_row(12, H0 + timedelta(hours=3, minutes=15), 1, version=2, error=1),
    eval_row(13, H0 + timedelta(hours=3, minutes=20), 1),
    eval_row(14, H0 + timedelta(hours=3, minutes=25), 0),
    eval_row(20, H0, None, config=SCORE_CONFIG, score=0.5),
    eval_row(21, H0 + timedelta(minutes=10), None, config=SCORE_CONFIG, score=0.25),
]

# Every span of an hour has the same latency, so its t-digest is exact.
SPAN_ROWS = [
    (PROJECT, "llm", H0, "a", "OK", 0.5, 200),
    (PROJECT, "llm", H0 + timedelta(minutes=5), "b", "ERROR", 0.25, 200),
    (PROJECT, "tool", H0 + timedelta(minutes=9), "c", "OK", 0.25, 200),
    (PROJECT, "llm", H0 + timedelta(hours=1), "d", "OK", 0.75, 400),
    (OTHER, "llm", H0, "e", "ERROR", 8.0, 9000),
    (PROJECT, "llm", H0 - timedelta(days=2), "f", "ERROR", 4.0, 50),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_series_") as database:
        # Insert-time collapse would keep one version of each eval row, so the
        # newest-version read would have nothing to choose between.
        with _ch_test_native_client(
            database=database, settings={"optimize_on_insert": 0}
        ) as client:
            client.execute(SPANS_DDL)
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time, id,"
                " status, cost, latency_ms) VALUES",
                SPAN_ROWS,
            )
            client.execute(EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, output_float, error, status,"
                " deleted, created_at, _peerdb_version) VALUES",
                EVAL_ROWS,
            )
            yield client


def system(ch, metric, start, end, bucket="hour"):
    sql, params = why_series.system_series_query(PROJECT, metric, start, end, bucket)
    rows = ch.execute(sql, params)
    return [(t.replace(tzinfo=None), round(v, 2), n) for t, v, n in rows]


def test_error_rate_series_counts_the_project_window_only(ch):
    assert system(ch, "error_rate", H0, H0 + timedelta(hours=2)) == [
        (H0, 33.33, 3),
        (H0 + timedelta(hours=1), 0.0, 1),
    ]


def test_cost_and_span_count_series_sum_the_project_hour(ch):
    end = H0 + timedelta(hours=2)
    assert system(ch, "cost", H0, end) == [
        (H0, 1.0, 3),
        (H0 + timedelta(hours=1), 0.75, 1),
    ]
    assert system(ch, "span_count", H0, end) == [
        (H0, 3, 3),
        (H0 + timedelta(hours=1), 1, 1),
    ]


def test_latency_series_are_the_hour_percentiles(ch):
    end = H0 + timedelta(hours=2)
    expected = [(H0, 200.0, 3), (H0 + timedelta(hours=1), 400.0, 1)]
    assert system(ch, "latency_p50", H0, end) == expected
    assert system(ch, "latency_p95", H0, end) == expected


def test_day_buckets_are_utc_days(ch):
    start, end = datetime(2026, 11, 27), datetime(2026, 12, 1)
    assert system(ch, "error_rate", start, end, "day") == [
        (datetime(2026, 11, 28), 100.0, 1),
        (datetime(2026, 11, 30), 25.0, 4),
    ]


def test_pass_rate_series_reads_the_newest_live_version_of_each_row(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    # Both versions of rows 1, 4 and 12 are stored, so the read has to pick one.
    stored = ch.execute("SELECT count() FROM tracer_eval_logger")
    assert stored == [(len(EVAL_ROWS),)]
    sql, params = why_series.eval_series_query(
        str(CONFIG), H0, H0 + timedelta(hours=4), "hour", PASS_FAIL
    )
    rows = ch.execute(sql, params)
    naive = [(t.replace(tzinfo=None), v, n) for t, v, n in rows]
    # In the fourth hour only rows 13 and 14 are completed. Counting rows that
    # are not completed would give 66.67 (33.33 or 66.67 for any one of them);
    # testing completion before picking the newest version would bring back
    # row 12's failed first version: 33.33 over 3.
    assert naive == [
        (H0, 50.0, 3),
        (H0 + timedelta(hours=1), 100.0, 1),
        (H0 + timedelta(hours=2), None, 1),
        (H0 + timedelta(hours=3), 50.0, 6),
    ]


def test_score_series_is_the_mean_score_in_percent(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    sql, params = why_series.eval_series_query(
        str(SCORE_CONFIG), H0, H0 + timedelta(hours=2), "hour", SCORE
    )
    rows = ch.execute(sql, params)
    assert [(t.replace(tzinfo=None), v, n) for t, v, n in rows] == [(H0, 37.5, 2)]
