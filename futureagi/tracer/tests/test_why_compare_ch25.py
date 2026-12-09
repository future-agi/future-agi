"""The comparison statement runs on a real ClickHouse: an eval scored on a trace
whose root span is not the LLM span is split by the prompt version that LLM
span ran, not "(not set)"; spans of other projects and eval rows of other
configs or outside the window stay out of both groups; an eval row with no
span of the project stays in the metric's whole only; each side carries its
spans' errors and cost; an empty peer list still binds; a score eval counts
each finite score in points and leaves out NaN and infinite scores; eval rows
with no trace, as a session eval writes them, come as one row of their own."""

from __future__ import annotations

import math
import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.tests.test_why_series_ch25 import (
    CONFIG,
    EVAL_DDL,
    OTHER_CONFIG,
    SCORE_CONFIG,
)

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000e1")
OTHER = uuid.UUID("00000000-0000-4000-8000-0000000000e2")
H0 = datetime(2026, 11, 30, 10)
OLD = uuid.UUID("00000000-0000-4000-8000-0000000000f1")
NEW = uuid.UUID("00000000-0000-4000-8000-0000000000f2")
# Traces on the new version, on the old one behind a root span, on the old one
# with the LLM span as root, and another project's trace.
T_NEW, T_OLD, T_ROOT, T_ELSEWHERE = (
    uuid.UUID(f"00000000-0000-4000-8000-00000000010{n}") for n in range(4)
)
METRIC = {"type": "eval_metric", "id": str(CONFIG), "output": PASS_FAIL}
WINDOW = (H0 - timedelta(hours=1), H0 + timedelta(hours=2))

# The columns these statements read.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    prompt_version_id Nullable(UUID),
    status String DEFAULT 'OK',
    model String DEFAULT '',
    provider String DEFAULT '',
    cost Float64 DEFAULT 0,
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
"""


def span(
    trace, span_id, kind, *, parent="", version=None, status="OK", model="", cost=0.0
):
    project = OTHER if trace == T_ELSEWHERE else PROJECT
    provider = "openai" if model else ""
    return (
        project,
        kind,
        H0,
        str(trace),
        span_id,
        parent,
        version,
        status,
        model,
        provider,
        cost,
    )


SPANS = [
    # The root is an agent span; the LLM span under it ran the new version.
    span(T_NEW, "a", "agent"),
    span(T_NEW, "aa", "llm", parent="a", version=NEW, model="gpt-5", cost=0.5),
    span(T_OLD, "b", "chain"),
    span(
        T_OLD,
        "bb",
        "llm",
        parent="b",
        version=OLD,
        model="gpt-4o",
        status="ERROR",
        cost=0.25,
    ),
    span(T_ROOT, "c", "llm", version=OLD, model="gpt-4o", cost=0.125),
    span(T_ELSEWHERE, "d", "llm", version=NEW, model="gpt-5", cost=4.0),
]


def score(n, trace, passed, *, at=H0, config=CONFIG):
    return (uuid.UUID(int=n), trace, config, passed, 0, 0, at, 1)


EVAL_ROWS = [
    score(1, T_NEW, 0),
    score(2, T_OLD, 1),
    score(3, T_ROOT, 1),
    score(4, T_NEW, 1, config=OTHER_CONFIG),
    # Its trace is another project's, so the spans read never joins it.
    score(5, T_ELSEWHERE, 1),
    score(6, T_OLD, 0, at=H0 - timedelta(days=3)),
]


def scored(n, trace, value):
    return (uuid.UUID(int=n), trace, SCORE_CONFIG, value, H0, 1)


# A score eval on the same traces, with a NaN and an infinite score.
SCORE_ROWS = [
    scored(30, T_NEW, 0.5),
    scored(31, T_OLD, 0.25),
    scored(32, T_ROOT, 0.75),
    scored(33, T_NEW, math.inf),
    scored(34, T_OLD, math.nan),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_compare_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time,"
                " trace_id, id, parent_span_id, prompt_version_id, status, model,"
                " provider, cost) VALUES",
                SPANS,
            )
            client.execute(EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, error, deleted, created_at,"
                " _peerdb_version) VALUES",
                EVAL_ROWS,
            )
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_float, created_at,"
                " _peerdb_version) VALUES",
                SCORE_ROWS,
            )
            yield client


# The eval table with a trace_id that can hold NULL, as a session eval writes
# it; NULL cannot be in the sorting key.
_NULLABLE_TRACE = EVAL_DDL.replace("trace_id UUID,", "trace_id Nullable(UUID),")
SESSION_EVAL_DDL = _NULLABLE_TRACE.replace("ORDER BY (trace_id, ", "ORDER BY (")
SESSION_EVAL_ROWS = [
    score(1, T_NEW, 0),
    score(2, T_OLD, 1),
    score(40, None, 1),
    score(41, None, 0),
]


@pytest.fixture(scope="module")
def ch_sessions():
    assert "trace_id Nullable(UUID)," in SESSION_EVAL_DDL
    assert "ORDER BY (custom_eval_config_id, id)" in SESSION_EVAL_DDL
    with _ch_test_owned_database("test_why_compare_sessions_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time,"
                " trace_id, id, parent_span_id, prompt_version_id, status, model,"
                " provider, cost) VALUES",
                SPANS,
            )
            client.execute(SESSION_EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, error, deleted, created_at,"
                " _peerdb_version) VALUES",
                SESSION_EVAL_ROWS,
            )
            yield client


def run(client, query):
    sql, params = query
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    return [dict(zip(names, row, strict=True)) for row in rows]


def by_side(rows, *keys):
    """Each group's row, keyed by ``had``; rows in neither group are left out."""
    return {
        row["had"]: tuple(row[key] for key in keys) for row in rows if row["member"]
    }


def outside(rows, *keys):
    return [tuple(row[key] for key in keys) for row in rows if not row["member"]]


def prompt(peers):
    return {"kind": "prompt", "value": str(NEW), "peers": [str(p) for p in peers]}


def test_an_eval_is_split_by_the_version_its_llm_span_ran(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_compare.compare_query(
        PROJECT, METRIC, *WINDOW, prompt([OLD]), [why_compare.MODEL]
    )
    rows = run(ch, query)
    assert by_side(rows, "traces", "m_sum", "y_sum", "model_set") == {
        1: (1, 1.0, 0.0, "openai/gpt-5"),
        0: (2, 2.0, 200.0, "openai/gpt-4o"),
    }
    # Every span of each trace, not only its LLM spans, for the other measures.
    assert by_side(rows, "e_sum", "s_sum", "c_sum") == {
        1: (0.0, 2.0, 0.5),
        0: (1.0, 3.0, 0.375),
    }
    # The eval row on another project's trace is in the whole, in no group.
    assert outside(rows, "had", "traces", "m_sum", "model_set") == [(0, 1, 1.0, "")]
    assert {row["day"].replace(tzinfo=None) for row in rows} == {datetime(2026, 11, 30)}


def test_an_empty_peer_list_still_binds(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_compare.compare_query(PROJECT, METRIC, *WINDOW, prompt([]), [])
    rows = run(ch, query)
    assert by_side(rows, "traces") == {1: (1,)}
    # The old version's traces and the other project's are outside both groups.
    assert outside(rows, "traces", "m_sum") == [(3, 3.0)]


def test_a_score_eval_counts_each_finite_score_in_points(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    metric = {"type": "eval_metric", "id": str(SCORE_CONFIG), "output": SCORE}
    query = why_compare.compare_query(PROJECT, metric, *WINDOW, prompt([OLD]), [])
    rows = run(ch, query)
    # 0.5 on the new version, 0.25 and 0.75 on the old one, times 100; the
    # NaN and infinite scores are left out, so every sum stays finite.
    assert by_side(rows, "traces", "m_sum", "y_sum", "y_sq") == {
        1: (1, 1.0, 50.0, 2500.0),
        0: (2, 2.0, 100.0, 6250.0),
    }
    assert outside(rows, "traces") == []


def test_error_rate_counts_every_span_of_each_trace(ch):
    model = {"kind": "model", "value": "openai/gpt-4o"}
    metric = {"type": "system_metric", "id": "error_rate"}
    query = why_compare.compare_query(PROJECT, metric, *WINDOW, model, [])
    rows = run(ch, query)
    # The old-version traces have 3 spans, one an error; the new one 2 spans.
    assert by_side(rows, "traces", "m_sum", "y_sum", "ym_sum") == {
        1: (2, 3.0, 100.0, 200.0),
        0: (1, 2.0, 0.0, 0.0),
    }
    assert by_side(rows, "e_sum", "s_sum", "c_sum") == {
        1: (1.0, 3.0, 0.375),
        0: (0.0, 2.0, 0.5),
    }
    assert outside(rows, "traces") == []
    assert {row["session_row"] for row in rows} == {0}


def test_eval_rows_with_no_trace_come_as_one_row_of_their_own(ch_sessions, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_compare.compare_query(PROJECT, METRIC, *WINDOW, prompt([OLD]), [])
    rows = run(ch_sessions, query)
    traced = [row for row in rows if not row["session_row"]]
    assert by_side(traced, "traces", "m_sum", "y_sum") == {
        1: (1, 1.0, 0.0),
        0: (1, 1.0, 100.0),
    }
    assert outside(traced, "traces") == []
    # Both rows with no trace are read, in neither group, as one row apart.
    apart = [
        (row["member"], row["traces"], row["m_sum"], row["y_sum"])
        for row in rows
        if row["session_row"]
    ]
    assert apart == [(0, 1, 2.0, 100.0)]
