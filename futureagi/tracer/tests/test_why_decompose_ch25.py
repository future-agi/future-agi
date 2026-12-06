"""The decompose statements run on a real ClickHouse: per segment and window,
the units and the sums of their values, over the project's span rows not
marked deleted, with units without a value as one not-set row; a span without
the attribute and eval rows take their segment from the earliest live span of
their trace that has one, looking back a day before the windows; and small
segments past the largest few fold into one remainder row."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import why_decompose
from tracer.tests.test_why_events_ch25 import H0, OTHER, PROJECT
from tracer.tests.test_why_series_ch25 import CONFIG, EVAL_DDL, OTHER_CONFIG

pytestmark = pytest.mark.integration

BEFORE = (H0 - timedelta(hours=2), H0)
AFTER = (H0, H0 + timedelta(hours=2))
T1, T2, T3, T4, T5 = (uuid.UUID(int=0xE0 + i) for i in range(1, 6))

# The columns these statements read, with the spans table's engine.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    service_name LowCardinality(String) DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String DEFAULT '',
    id String,
    status String DEFAULT 'OK',
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
"""

EMAIL = {"channel": "email"}
CHAT = {"channel": "chat"}
SPANS = [
    # project, start, id, trace, service, status, attributes, deleted
    (PROJECT, H0 - timedelta(hours=1), "a", "", "", "OK", EMAIL, 0),
    (PROJECT, H0 - timedelta(hours=1), "b", "", "", "OK", EMAIL, 0),
    (PROJECT, H0 - timedelta(minutes=50), "c", "", "", "ERROR", CHAT, 0),
    (PROJECT, H0 - timedelta(minutes=40), "d", "", "", "OK", CHAT, 0),
    (PROJECT, H0 - timedelta(minutes=30), "e", "", "", "OK", {}, 0),
    (PROJECT, H0 + timedelta(minutes=5), "f", "", "", "ERROR", EMAIL, 0),
    (PROJECT, H0 + timedelta(minutes=6), "g", "", "", "ERROR", EMAIL, 0),
    (PROJECT, H0 + timedelta(minutes=7), "h", "", "", "OK", CHAT, 0),
    (PROJECT, H0 + timedelta(minutes=8), "i", "", "", "ERROR", {}, 0),
    # Another project, a deleted span and a span before the windows.
    (OTHER, H0 + timedelta(minutes=5), "j", "", "", "ERROR", EMAIL, 0),
    (PROJECT, H0 + timedelta(minutes=9), "k", "", "", "OK", EMAIL, 1),
    (PROJECT, H0 - timedelta(hours=5), "l", "", "", "ERROR", EMAIL, 0),
    # Traces for the eval rows. T1's root span has no service; a later span
    # of the trace does. T3 never sends one; T4 lives in another project.
    (PROJECT, H0 - timedelta(hours=3), "t1-root", str(T1), "", "OK", {}, 0),
    (PROJECT, H0 - timedelta(hours=2), "t1-llm", str(T1), "billing", "OK", {}, 0),
    (PROJECT, H0 - timedelta(hours=1), "t2", str(T2), "search", "OK", {}, 0),
    (PROJECT, H0 + timedelta(minutes=1), "t3", str(T3), "", "OK", {}, 0),
    (OTHER, H0 + timedelta(minutes=1), "t4", str(T4), "billing", "OK", {}, 0),
    # The channel sent on T5's root span only, then on one later span: the
    # failing tool span takes the root's chat, the later span keeps its email.
    (PROJECT, H0 + timedelta(minutes=10), "t5-root", str(T5), "", "OK", CHAT, 0),
    (PROJECT, H0 + timedelta(minutes=11), "t5-tool", str(T5), "", "ERROR", {}, 0),
    (PROJECT, H0 + timedelta(minutes=12), "t5-mail", str(T5), "", "OK", EMAIL, 0),
    # An empty value is not set.
    (PROJECT, H0 + timedelta(minutes=13), "m", "", "", "OK", {"channel": ""}, 0),
]

# A project and an eval config of their own, so the reads above stay as they
# are. T6's channel is on its root span only, which starts before the windows
# but inside the lookback; an earlier deleted span of the trace carries
# another channel. T7's channel is on a root span older than the lookback.
LOOKBACK = uuid.UUID("00000000-0000-4000-8000-0000000000a3")
LOOKBACK_CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c4")
T6, T7 = uuid.UUID(int=0xE6), uuid.UUID(int=0xE7)
OLD = BEFORE[0] - why_decompose.TRACE_LOOKBACK - timedelta(hours=1)
SPANS += [
    (LOOKBACK, H0 - timedelta(hours=4), "t6-gone", str(T6), "", "OK", EMAIL, 1),
    (LOOKBACK, H0 - timedelta(hours=3), "t6-root", str(T6), "", "OK", CHAT, 0),
    (LOOKBACK, H0 - timedelta(hours=1), "t6-tool", str(T6), "", "ERROR", {}, 0),
    (LOOKBACK, OLD, "t7-root", str(T7), "", "OK", EMAIL, 0),
    (LOOKBACK, H0 + timedelta(minutes=5), "t7-tool", str(T7), "", "OK", {}, 0),
]


def eval_row(n, trace, at, passed, *, version=1, deleted=0, config=CONFIG):
    return (uuid.UUID(int=n), trace, config, passed, 0, deleted, at, version)


EVALS = [
    eval_row(1, T1, H0 - timedelta(minutes=30), 1),
    eval_row(2, T1, H0 + timedelta(minutes=30), 0),
    eval_row(3, T2, H0 - timedelta(minutes=30), 1),
    eval_row(4, T2, H0 + timedelta(minutes=30), 1),
    eval_row(5, T3, H0 + timedelta(minutes=30), 0),
    eval_row(6, T4, H0 + timedelta(minutes=30), 0),
    # Live, then deleted; and another config's row.
    eval_row(7, T2, H0 + timedelta(minutes=40), 1),
    eval_row(7, T2, H0 + timedelta(minutes=40), 1, version=2, deleted=1),
    eval_row(8, T1, H0 + timedelta(minutes=40), 1, config=OTHER_CONFIG),
    # The lookback project's rows, one per trace.
    eval_row(31, T6, H0 - timedelta(minutes=30), 1, config=LOOKBACK_CONFIG),
    eval_row(32, T7, H0 + timedelta(minutes=30), 0, config=LOOKBACK_CONFIG),
]

SCORE_CONFIG = uuid.UUID("00000000-0000-4000-8000-0000000000c3")
SCORES = [
    # id, trace, config, score, created, version
    (uuid.UUID(int=21), T1, SCORE_CONFIG, 0.5, H0 - timedelta(minutes=30), 1),
    (uuid.UUID(int=22), T1, SCORE_CONFIG, 0.25, H0 + timedelta(minutes=30), 1),
    # Scored after the change only, and a row without a score.
    (uuid.UUID(int=23), T2, SCORE_CONFIG, 0.75, H0 + timedelta(minutes=30), 1),
    (uuid.UUID(int=24), T2, SCORE_CONFIG, None, H0 - timedelta(minutes=30), 1),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_decompose_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(
                "INSERT INTO spans (project_id, start_time, id, trace_id,"
                " service_name, status, attrs_string, is_deleted) VALUES",
                SPANS,
            )
            client.execute(EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, error, deleted, created_at,"
                " _peerdb_version) VALUES",
                EVALS,
            )
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_float, created_at,"
                " _peerdb_version) VALUES",
                SCORES,
            )
            yield client


def segments(client, query):
    sql, params = query
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    found = [dict(zip(names, row, strict=True)) for row in rows]
    return sorted(
        (r["has_value"], r["segment"], r["n0"], r["s0"], r["n1"], r["s1"])
        for r in found
    )


def test_error_rate_splits_by_a_bound_attribute_key(ch):
    query = why_decompose.span_segments_query(
        PROJECT, "error_rate", BEFORE, AFTER, "attr:channel"
    )
    assert segments(ch, query) == [
        # Spans without a value, the eval traces' spans among them.
        (0, "", 3, 0.0, 3, 100.0),
        (1, "chat", 2, 100.0, 3, 100.0),
        (1, "email", 2, 0.0, 3, 200.0),
    ]


def test_small_segments_past_the_largest_fold_into_one_remainder_row(ch):
    sql, params = why_decompose.span_segments_query(
        PROJECT, "error_rate", BEFORE, AFTER, "attr:channel"
    )
    # Keep only the largest segment; email and chat are under the unit floor.
    params["kept_segments"] = 1
    rows, columns = ch.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    found = sorted(
        (r["rest"], r["has_value"], r["segment"], r["n0"], r["s0"], r["n1"], r["s1"])
        for r in (dict(zip(names, row, strict=True)) for row in rows)
    )
    assert found == [
        (0, 0, "", 3, 0.0, 3, 100.0),
        (1, 0, "", 4, 100.0, 6, 300.0),
    ]


def test_pass_rate_splits_by_the_service_of_each_row_s_trace(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_decompose.eval_segments_query(
        PROJECT, str(CONFIG), PASS_FAIL, BEFORE, AFTER, "service_name"
    )
    assert segments(ch, query) == [
        (0, "", 0, 0.0, 2, 0.0),
        (1, "billing", 1, 100.0, 1, 0.0),
        (1, "search", 1, 100.0, 1, 100.0),
    ]


LOOKED_BACK = [
    # T7's only channel is older than the lookback, so its unit is not set.
    (0, "", 0, 0.0, 1, 0.0),
    # T6 takes the live root's chat, not the deleted span's email.
    (1, "chat", 1, 100.0, 0, 0.0),
]


def test_spans_take_a_trace_value_sent_before_the_windows(ch):
    # The deleted span is stored, so only the read's own filter leaves it out.
    assert ch.execute("SELECT count() FROM spans WHERE id = 't6-gone'") == [(1,)]
    query = why_decompose.span_segments_query(
        LOOKBACK, "error_rate", BEFORE, AFTER, "attr:channel"
    )
    assert segments(ch, query) == LOOKED_BACK


def test_eval_rows_take_a_trace_value_sent_before_the_windows(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_decompose.eval_segments_query(
        LOOKBACK, str(LOOKBACK_CONFIG), PASS_FAIL, BEFORE, AFTER, "attr:channel"
    )
    assert segments(ch, query) == LOOKED_BACK


def test_mean_score_sums_are_numbers_on_a_side_without_rows(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_decompose.eval_segments_query(
        PROJECT, str(SCORE_CONFIG), SCORE, BEFORE, AFTER, "service_name"
    )
    assert segments(ch, query) == [
        (1, "billing", 1, 50.0, 1, 25.0),
        (1, "search", 0, 0.0, 1, 75.0),
    ]
