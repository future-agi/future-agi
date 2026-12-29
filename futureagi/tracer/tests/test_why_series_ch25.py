"""The series statements run on a real ClickHouse: system metrics over the
spans hourly aggregate states, for the project and window only, in hour and
day buckets, and inside scope filters; eval metrics over the eval logger,
newest version of each row, live rows only, with both versions of a row
stored."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import why_series
from tracer.services.why import deployment_sample
from tracer.services.why.collectors import eval as eval_lane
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
    # Errored: not counted, neither in the pass rate nor in units.
    eval_row(3, H0 + timedelta(minutes=20), None, error=1),
    # Live, then deleted: the older live version never comes back.
    eval_row(4, H0 + timedelta(minutes=30), 1),
    eval_row(4, H0 + timedelta(minutes=30), 1, version=2, deleted=1),
    eval_row(5, H0, 1, config=OTHER_CONFIG),
    eval_row(6, H0 + timedelta(hours=1), 1),
    eval_row(7, H0 - timedelta(days=2), 0),
    # An hour with only an errored row has no counted rows: no value, no units.
    eval_row(8, H0 + timedelta(hours=2), None, error=1),
    # Not completed, so not counted, even with a pass/fail value set: errored,
    # still running, or errored by status.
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
    # Scores on rows that errored or are still pending are not counted.
    eval_row(
        22, H0 + timedelta(minutes=20), None, config=SCORE_CONFIG, score=1.0, error=1
    ),
    eval_row(
        23,
        H0 + timedelta(minutes=30),
        None,
        config=SCORE_CONFIG,
        score=1.0,
        status="pending",
    ),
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

# The production column the scope's service filter reads; the attribute
# filter reads the shared fixture's attrs_string map.
SERVICE_DDL = (
    "ALTER TABLE spans ADD COLUMN service_name LowCardinality(String) DEFAULT ''"
)
# Spans of their own project, so the unscoped series above are unchanged.
SCOPED = uuid.UUID("00000000-0000-4000-8000-0000000000a3")
SCOPE = [
    {"key": "attr:language", "op": "eq", "value": "Spanish"},
    {"key": "service_name", "op": "eq", "value": "checkout"},
]
# A window that is not hour-aligned: its first and last hours are edge
# hours read from raw rows, the two between are whole hours.
SCOPED_START = H0 + timedelta(minutes=30)
SCOPED_END = H0 + timedelta(hours=3, minutes=30)


def scoped_row(minutes, row_id, status, service, language=None, project=SCOPED):
    attrs = {"language": language} if language else {}
    return (project, H0 + timedelta(minutes=minutes), row_id, status, service, attrs)


SCOPED_ROWS = [
    # First edge hour: before the window, a match, a wrong service.
    scoped_row(10, "s1", "ERROR", "checkout", "Spanish"),
    scoped_row(40, "s2", "ERROR", "checkout", "Spanish"),
    scoped_row(50, "s3", "ERROR", "billing", "Spanish"),
    # Whole hour: a match stored in other cases, then another language.
    scoped_row(65, "s4", "OK", "Checkout", "spanish"),
    scoped_row(70, "s5", "ERROR", "checkout", "English"),
    # Whole hour: no language at all, then a match in capitals.
    scoped_row(140, "s6", "ERROR", "checkout"),
    scoped_row(150, "s7", "ERROR", "CHECKOUT", "SPANISH"),
    # Last edge hour: a match, another language, then after the window.
    scoped_row(190, "s8", "OK", "checkout", "Spanish"),
    scoped_row(200, "s9", "ERROR", "checkout", "French"),
    scoped_row(220, "s10", "ERROR", "checkout", "Spanish"),
    # Another project's matching span.
    scoped_row(75, "s11", "ERROR", "checkout", "Spanish", project=OTHER),
]

# Spans stored in more than one version, in a project of their own. All the
# versions go in one insert, with no collapse on insert, so every version is
# stored and the read has to pick the latest one.
REVISED = uuid.UUID("00000000-0000-4000-8000-0000000000a4")


def revised_row(minutes, row_id, status, language, version, deleted=0):
    at = H0 + timedelta(minutes=minutes)
    attrs = {"language": language}
    return (REVISED, at, row_id, status, "checkout", attrs, deleted, version)


REVISED_ROWS = [
    # Matched, then its language changed: it no longer matches.
    revised_row(65, "r1", "ERROR", "Spanish", 1),
    revised_row(65, "r1", "ERROR", "English", 2),
    # Matched, then deleted with the same values.
    revised_row(70, "r2", "ERROR", "Spanish", 1),
    revised_row(70, "r2", "ERROR", "Spanish", 2, deleted=1),
    # Did not match, then its language changed to the filter's.
    revised_row(75, "r3", "OK", "English", 1),
    revised_row(75, "r3", "OK", "Spanish", 2),
    # Matched, and never changed.
    revised_row(80, "r4", "OK", "Spanish", 1),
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
            # The spans rows go in as separate parts; a background merge would
            # collapse the stored versions the latest-version case counts.
            client.execute("SYSTEM STOP MERGES spans")
            client.execute(SERVICE_DDL)
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time, id,"
                " status, cost, latency_ms) VALUES",
                SPAN_ROWS,
            )
            client.execute(
                "INSERT INTO spans (project_id, start_time, id, status,"
                " service_name, attrs_string) VALUES",
                SCOPED_ROWS,
            )
            client.execute(
                "INSERT INTO spans (project_id, start_time, id, status,"
                " service_name, attrs_string, is_deleted, _version) VALUES",
                REVISED_ROWS,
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


def scoped_series(ch, metric, filters):
    sql, params = why_series.system_series_query(
        SCOPED, metric, SCOPED_START, SCOPED_END, "hour", filters
    )
    rows = ch.execute(sql, params)
    return [(t.replace(tzinfo=None), round(v, 2), n) for t, v, n in rows]


SCOPED_HOURS = [H0 + timedelta(hours=n) for n in range(4)]


def test_a_scoped_series_counts_only_the_matching_spans_in_the_window(ch):
    # Each hour of the window holds two of the project's spans; the spans
    # just outside the window's edges are left out.
    assert scoped_series(ch, "span_count", ()) == [(t, 2, 2) for t in SCOPED_HOURS]
    # One span an hour matches both filters, in the edge hours and in the
    # whole hours, whatever the case it was stored in.
    assert scoped_series(ch, "span_count", SCOPE) == [(t, 1, 1) for t in SCOPED_HOURS]
    assert scoped_series(ch, "error_rate", SCOPE) == [
        (SCOPED_HOURS[0], 100.0, 1),
        (SCOPED_HOURS[1], 0.0, 1),
        (SCOPED_HOURS[2], 100.0, 1),
        (SCOPED_HOURS[3], 0.0, 1),
    ]


def test_each_scope_filter_narrows_the_series_on_its_own(ch):
    language, service = SCOPE
    assert scoped_series(ch, "span_count", [language]) == [
        (SCOPED_HOURS[0], 2, 2),
        (SCOPED_HOURS[1], 1, 1),
        (SCOPED_HOURS[2], 1, 1),
        (SCOPED_HOURS[3], 1, 1),
    ]
    assert scoped_series(ch, "span_count", [service]) == [
        (SCOPED_HOURS[0], 1, 1),
        (SCOPED_HOURS[1], 2, 2),
        (SCOPED_HOURS[2], 2, 2),
        (SCOPED_HOURS[3], 2, 2),
    ]


def test_a_scoped_series_reads_each_spans_latest_live_version(ch):
    # Both versions of r1 to r3 are stored, so the read has to pick one.
    stored = ch.execute(
        "SELECT count() FROM spans WHERE project_id = %(p)s", {"p": REVISED}
    )
    assert stored == [(len(REVISED_ROWS),)]
    hour = H0 + timedelta(hours=1)
    sql, params = why_series.system_series_query(
        REVISED, "span_count", H0, H0 + timedelta(hours=2), "hour", SCOPE
    )
    rows = [(t.replace(tzinfo=None), v, n) for t, v, n in ch.execute(sql, params)]
    # r3 as it now stands and r4; not r1's or r2's earlier versions, nor
    # r2's tombstone.
    assert rows == [(hour, 2, 2)]
    sql, params = why_series.system_series_query(
        REVISED, "error_rate", H0, H0 + timedelta(hours=2), "hour", SCOPE
    )
    rows = [(t.replace(tzinfo=None), v, n) for t, v, n in ch.execute(sql, params)]
    assert rows == [(hour, 0.0, 2)]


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
    # row 12's failed first version: 33.33 over 3. Units are the counted rows
    # the value is computed over, never the errored or unfinished ones.
    assert naive == [
        (H0, 50.0, 2),
        (H0 + timedelta(hours=1), 100.0, 1),
        (H0 + timedelta(hours=2), None, 0),
        (H0 + timedelta(hours=3), 50.0, 2),
    ]


def test_score_series_is_the_mean_score_in_percent(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    sql, params = why_series.eval_series_query(
        str(SCORE_CONFIG), H0, H0 + timedelta(hours=2), "hour", SCORE
    )
    rows = ch.execute(sql, params)
    # Rows 22 and 23 (errored, pending) carry a score but are not counted.
    assert [(t.replace(tzinfo=None), v, n) for t, v, n in rows] == [(H0, 37.5, 2)]


@pytest.mark.parametrize(
    ("config", "output"), [(CONFIG, PASS_FAIL), (SCORE_CONFIG, SCORE)]
)
def test_series_units_are_the_rows_the_version_sample_reads(
    ch, settings, monkeypatch, config, output
):
    # The change journey compares each period's units with the version sample
    # and drops the evidence when they differ; errored, pending and unscored
    # rows must not count on either side.
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    # The owned table has no definition hash column.
    monkeypatch.setattr(eval_lane, "_has_hash_column", lambda *_: False)
    start, end = H0, H0 + timedelta(hours=4)
    sql, params = why_series.eval_series_query(str(config), start, end, "hour", output)
    units = sum(n for _, _, n in ch.execute(sql, params))
    metric = {"type": "eval_metric", "id": str(config), "output": output}
    sql, params = deployment_sample._eval_query(metric, start, end, 100)
    sampled = ch.execute(sql, params)
    assert units == len(sampled) == (5 if output == PASS_FAIL else 2)
