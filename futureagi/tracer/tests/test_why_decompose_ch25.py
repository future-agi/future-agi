"""The decompose statements run on a real ClickHouse: per segment and window,
the units and the sums of their values, over the project's span rows not
marked deleted, with units without a value as one not-set row; a span without
the attribute and eval rows take their segment from the earliest live span of
their trace that has one, looking back a day before the windows; small
segments past the largest few fold into one remainder row; and the cost read
counts each trace once, with all its cost and tokens, in the window its root
span starts in, keeping each physical span's newest version before it is held
to the windows, leaving out repeated summary usage and counting usage of
unknown price apart."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders import trace_usage
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.v2.query_builders import why_decompose
from tracer.services.why import decompose
from tracer.tests.test_why_events_ch25 import H0, OTHER, PROJECT
from tracer.tests.test_why_series_ch25 import CONFIG, EVAL_DDL, OTHER_CONFIG

pytestmark = pytest.mark.integration

BEFORE = (H0 - timedelta(hours=2), H0)
AFTER = (H0, H0 + timedelta(hours=2))
T1, T2, T3, T4, T5 = (uuid.UUID(int=0xE0 + i) for i in range(1, 6))

# The columns these statements read, with the spans table's engine and its
# replacement key. Each version is its own partition, so a span's versions
# are never merged into one row, as in parts not merged yet.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type LowCardinality(String) DEFAULT '',
    service_name LowCardinality(String) DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String DEFAULT '',
    id String,
    parent_span_id String DEFAULT '',
    name String DEFAULT '',
    status String DEFAULT 'OK',
    attrs_string Map(LowCardinality(String), String) DEFAULT map(),
    total_tokens Nullable(Int32),
    prompt_tokens Nullable(Int32),
    completion_tokens Nullable(Int32),
    cost Nullable(Float64),
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PARTITION BY _version
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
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


# A project of its own for the cost read, so the reads above stay as they are.
COST_PROJECT = uuid.UUID("00000000-0000-4000-8000-0000000000a4")


def cost_span(at, span, trace, parent, cost, prompt, completion, **fields):
    """One span of the cost read: project, start, id, trace, parent, deleted,
    cost, prompt tokens, completion tokens, version, service, kind, name,
    total tokens and attributes."""
    return (
        fields.get("project", COST_PROJECT),
        H0 + at,
        span,
        trace,
        parent,
        fields.get("deleted", 0),
        cost,
        prompt,
        completion,
        fields.get("version", 1),
        fields.get("service", ""),
        fields.get("kind", ""),
        fields.get("name", ""),
        fields.get("total"),
        fields.get("attrs", {}),
    )


MIN = timedelta(minutes=1)
COST_SPANS = [
    # c1 starts before the change; its root span has no cost or tokens.
    cost_span(-90 * MIN, "c1-root", "c1", "", None, None, None),
    cost_span(-80 * MIN, "c1-llm", "c1", "c1-root", 0.5, 100, 50),
    # c2 starts before the change and runs past it: it counts before, with
    # the cost and tokens of every span.
    cost_span(-30 * MIN, "c2-llm", "c2", "", 0.25, 40, None),
    cost_span(10 * MIN, "c2-late", "c2", "c2-llm", 0.25, 60, 0),
    cost_span(20 * MIN, "c3-llm", "c3", "", 1.0, 300, 100),
    # A span stored twice counts its newest version only, and a span whose
    # newest version is deleted counts nothing.
    cost_span(40 * MIN, "c3-tool", "c3", "c3-llm", 2.0, 500, 0),
    cost_span(40 * MIN, "c3-tool", "c3", "c3-llm", 0.5, 100, 0, version=2),
    cost_span(-70 * MIN, "c1-redo", "c1", "c1-root", 3.0, 600, 0),
    cost_span(-70 * MIN, "c1-redo", "c1", "c1-root", 3.0, 600, 0, version=2, deleted=1),
    # A deleted span, a span without a trace, a trace before the windows and
    # another project's trace.
    cost_span(25 * MIN, "c3-gone", "c3", "c3-llm", 5.0, 900, 100, deleted=1),
    cost_span(30 * MIN, "loose", "", "", 9.0, 900, 100),
    cost_span(-300 * MIN, "c4-old", "c4", "", 7.0, 900, 100),
    cost_span(10 * MIN, "c5-other", "c5", "", 3.0, 900, 100, project=OTHER),
]

# Projects of their own for each rule of the cost read.
PHYSICAL, MOVED, ROOTS, STRADDLE, SUMMARY, PRICED, FRACTION = (
    uuid.UUID(f"00000000-0000-4000-8000-0000000000b{i}") for i in range(1, 8)
)
SECOND = timedelta(seconds=1)
ALPHA = {"project": PHYSICAL, "service": "alpha", "kind": "llm"}
BETA = {"project": PHYSICAL, "service": "beta", "kind": "llm"}
AGENT = {"project": SUMMARY, "kind": "agent", "name": trace_usage.SUMMARY_NAME}
CALL = {"project": SUMMARY, "kind": "llm", "total": 100}
PRICED_CALL = {"project": PRICED, "kind": "llm"}
UNKNOWN_PRICE = {**PRICED_CALL, "attrs": {"fi.cost.kind": "unknown"}}
COST_SPANS += [
    # Two calls from different services share a span id, and the first is
    # replaced by a newer version of itself: both calls count, the first at
    # its newest version.
    cost_span(-30 * MIN, "p-root", "p1", "", None, None, None, project=PHYSICAL),
    cost_span(-20 * MIN, "p-call", "p1", "p-root", 0.5, 100, 0, **ALPHA),
    cost_span(-20 * MIN, "p-call", "p1", "p-root", 0.25, 50, 0, version=2, **ALPHA),
    cost_span(-20 * MIN, "p-call", "p1", "p-root", 0.5, 100, 0, **BETA),
    # A run written in the before window, then moved within the hour into the
    # gap between the windows (BEFORE_GAP), counts on neither side.
    cost_span(-100 * MIN, "m-kept", "m1", "", 0.5, 50, 0, project=MOVED),
    cost_span(-40 * MIN, "m-moved", "m2", "", 1.0, 100, 0, project=MOVED),
    cost_span(-20 * MIN, "m-moved", "m2", "", 1.0, 100, 0, project=MOVED, version=2),
    # A trace with two root spans counts once.
    cost_span(-10 * MIN, "r-only", "r0", "", 2.0, 200, 0, project=ROOTS),
    cost_span(10 * MIN, "r-first", "r1", "", 1.0, 100, 0, project=ROOTS),
    cost_span(20 * MIN, "r-second", "r1", "", 1.0, 100, 0, project=ROOTS),
    # Two runs of the same cost; the first starts before the change and makes
    # its call after it.
    cost_span(-10 * MIN, "s1-root", "s1", "", None, None, None, project=STRADDLE),
    cost_span(5 * MIN, "s1-call", "s1", "s1-root", 1.0, 100, 0, project=STRADDLE),
    cost_span(30 * MIN, "s2-root", "s2", "", None, None, None, project=STRADDLE),
    cost_span(40 * MIN, "s2-call", "s2", "s2-root", 1.0, 100, 0, project=STRADDLE),
    # The same agent run on both sides; after the change its wrapper also
    # reports its call's usage, which is the same usage again.
    cost_span(-30 * MIN, "w0-root", "w0", "", None, None, None, **AGENT),
    cost_span(-25 * MIN, "w0-call", "w0", "w0-root", 1.0, 80, 20, **CALL),
    cost_span(30 * MIN, "w1-root", "w1", "", 1.0, 80, 20, total=100, **AGENT),
    cost_span(35 * MIN, "w1-call", "w1", "w1-root", 1.0, 80, 20, **CALL),
    # Before: a call the provider priced at zero. After: a priced call and a
    # call of unknown price.
    cost_span(-30 * MIN, "q0", "q0", "", 0.0, 100, 0, **PRICED_CALL),
    cost_span(30 * MIN, "q1", "q1", "", 1.0, 100, 0, **PRICED_CALL),
    cost_span(40 * MIN, "q2", "q2", "", None, 100, 0, **UNKNOWN_PRICE),
    # Runs a quarter of a second either side of the half-second bounds of
    # SUBSECOND_BEFORE and SUBSECOND_AFTER.
    *(
        cost_span(at, f"f{cost:g}", f"f{cost:g}", "", cost, 1, 0, project=FRACTION)
        for at, cost in (
            (-60 * MIN + SECOND / 4, 1.0),
            (SECOND / 4, 2.0),
            (SECOND * 5 / 4, 4.0),
            (SECOND * 7 / 4, 8.0),
            (60 * MIN + SECOND / 4, 16.0),
            (60 * MIN + SECOND * 3 / 4, 32.0),
        )
    ),
]
# A gap between the windows, from half an hour before the change.
BEFORE_GAP = (BEFORE[0], H0 - 30 * MIN)
# Windows whose four bounds fall half a second past the second.
SUBSECOND_BEFORE = (H0 - 60 * MIN + SECOND / 2, H0 + SECOND / 2)
SUBSECOND_AFTER = (H0 + SECOND * 3 / 2, H0 + 60 * MIN + SECOND / 2)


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
# Scores on rows that errored or are still pending: never counted.
UNFINISHED_SCORES = [
    # id, trace, config, score, error, status, created, version
    (uuid.UUID(int=25), T1, SCORE_CONFIG, 1.0, 1, "completed", H0 + 30 * MIN, 1),
    (uuid.UUID(int=26), T2, SCORE_CONFIG, 1.0, 0, "pending", H0 - 30 * MIN, 1),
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
            client.execute(
                "INSERT INTO spans (project_id, start_time, id, trace_id,"
                " parent_span_id, is_deleted, cost, prompt_tokens,"
                " completion_tokens, _version, service_name, observation_type,"
                " name, total_tokens, attrs_string) VALUES",
                COST_SPANS,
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
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_float, error, status, created_at,"
                " _peerdb_version) VALUES",
                UNFINISHED_SCORES,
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


def test_many_spans_of_one_service_fit_a_small_segment_limit(ch):
    project = uuid.uuid4()
    ch.execute(
        "INSERT INTO spans (project_id, trace_id, id, start_time, service_name) VALUES",
        [(project, "trace", str(i), H0, "checkout") for i in range(64)],
    )
    sql, params = why_decompose.span_segments_query(
        project, "error_rate", BEFORE, AFTER, "service_name"
    )
    params["group_rows"] = 4
    assert segments(ch, (sql, params)) == [(1, "checkout", 0, 0.0, 64, 0.0)]


def test_picked_segments_use_current_span_and_trace_values(ch, settings):
    project, config, trace = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    at = H0 - MIN
    ch.execute(
        "INSERT INTO spans (project_id, trace_id, id, start_time, status,"
        " attrs_string, is_deleted, _version) VALUES",
        [
            (project, str(trace), "root", at, "ERROR", EMAIL, 0, 1),
            (project, str(trace), "root", at, "OK", CHAT, 0, 2),
            (project, str(trace), "child", H0, "ERROR", {}, 0, 1),
            (project, str(trace), "gone", at - MIN, "ERROR", EMAIL, 0, 1),
            (project, str(trace), "gone", at - MIN, "ERROR", EMAIL, 1, 2),
            (project, str(trace), "moved", at - MIN, "ERROR", EMAIL, 0, 1),
            (project, str(trace), "moved", AFTER[1], "ERROR", EMAIL, 0, 2),
        ],
    )
    query = why_decompose.span_segments_query(
        project, "error_rate", BEFORE, AFTER, "attr:channel"
    )
    assert segments(ch, query) == [(1, "chat", 1, 0.0, 1, 100.0)]

    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    ch.execute(
        "INSERT INTO tracer_eval_logger (id, trace_id, custom_eval_config_id,"
        " output_bool, error, deleted, created_at, _peerdb_version) VALUES",
        [eval_row(51, trace, H0, 1, config=config)],
    )
    query = why_decompose.eval_segments_query(
        project, str(config), PASS_FAIL, BEFORE, AFTER, "attr:channel"
    )
    assert segments(ch, query) == [(1, "chat", 0, 0.0, 1, 100.0)]


def test_a_corrected_start_replaces_its_old_row_within_the_reach_only(ch):
    project = uuid.uuid4()
    reach = why_decompose.VERSION_REACH
    ch.execute(
        "INSERT INTO spans (project_id, id, start_time, service_name, _version) VALUES",
        [
            (project, "earlier", H0, "checkout", 1),
            (project, "earlier", BEFORE[0] - reach, "checkout", 2),
            (project, "later", H0, "checkout", 1),
            (project, "later", AFTER[1] + reach - MIN, "checkout", 2),
            # Moved further than any read looks: its old row still counts.
            (project, "far", H0, "checkout", 1),
            (project, "far", AFTER[1] + reach, "checkout", 2),
        ],
    )
    query = why_decompose.span_segments_query(
        project, "error_rate", BEFORE, AFTER, "service_name"
    )
    assert segments(ch, query) == [(1, "checkout", 0, 0.0, 1, 0.0)]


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


def test_cost_reads_traces_with_their_cost_and_tokens_per_window(ch):
    # Both versions of each span are stored, so only the read keeps the newest.
    stored = (
        "SELECT id, count() FROM spans WHERE id IN ('c3-tool', 'c1-redo') GROUP BY id"
    )
    assert dict(ch.execute(stored)) == {"c3-tool": 2, "c1-redo": 2}
    found = cost_read(ch, COST_PROJECT)
    # c1 and c2 before the change, c3 after it. Before: c1-llm, c2-llm and
    # c2-late, which runs past the change. After: c3-llm and c3-tool's newest
    # version.
    assert (found["n0"], found["k0"], found["n1"], found["k1"]) == (2, 250, 1, 500)
    assert found["s0"] == pytest.approx(1.0) and found["s1"] == pytest.approx(1.5)
    assert (found["u0"], found["u1"]) == (0, 0)


def test_cost_read_of_a_project_without_spans_is_one_row_of_zeros(ch):
    empty = uuid.UUID("00000000-0000-4000-8000-0000000000a5")
    sql, params = why_decompose.cost_factors_query(empty, BEFORE, AFTER)
    assert ch.execute(sql, params) == [(0, 0.0, 0, 0, 0, 0.0, 0, 0)]


def run_on(client):
    """A read runner over ``client`` that answers rows as dicts."""

    def run(sql, params):
        rows, columns = client.execute(sql, params, with_column_types=True)
        names = [name for name, _ in columns]
        return [dict(zip(names, row, strict=True)) for row in rows]

    return run


def cost_read(client, project, before=BEFORE, after=AFTER):
    rows = run_on(client)(*why_decompose.cost_factors_query(project, before, after))
    assert len(rows) == 1
    return rows[0]


def sums(row):
    return (row["n0"], row["s0"], row["k0"], row["n1"], row["s1"], row["k1"])


def test_cost_keeps_every_physical_span_that_shares_a_span_id(ch):
    # Both calls named p-call count, the replaced one at its newest version.
    assert sums(cost_read(ch, PHYSICAL)) == pytest.approx((1, 0.75, 150, 0, 0.0, 0))


def test_a_correction_into_the_gap_does_not_bring_back_the_old_version(ch):
    stored = "SELECT count() FROM spans WHERE id = 'm-moved'"
    assert ch.execute(stored) == [(2,)]
    found = cost_read(ch, MOVED, BEFORE_GAP, AFTER)
    assert sums(found) == pytest.approx((1, 0.5, 50, 0, 0.0, 0))


def test_a_trace_with_two_root_spans_counts_once(ch):
    found = cost_read(ch, ROOTS)
    assert sums(found) == pytest.approx((1, 2.0, 200, 1, 2.0, 200))


def test_a_run_across_the_change_is_charged_to_its_own_side(ch):
    found = cost_read(ch, STRADDLE)
    assert sums(found) == pytest.approx((1, 1.0, 100, 1, 1.0, 100))
    factors = decompose.cost_factors(found)
    assert factors[decompose.TOKENS_PER_TRACE]["change"] == pytest.approx(0.0)
    assert factors[decompose.COST_PER_TOKEN]["change"] == pytest.approx(0.0)


def test_a_wrapper_repeating_its_call_s_usage_moves_no_factor(ch):
    found = cost_read(ch, SUMMARY)
    assert sums(found) == pytest.approx((1, 1.0, 100, 1, 1.0, 100))
    factors = decompose.cost_factors(found)
    assert factors[decompose.TOKENS_PER_TRACE]["change"] == pytest.approx(0.0)
    assert factors[decompose.COST_PER_TOKEN]["change"] == pytest.approx(0.0)


def test_usage_of_unknown_price_is_counted_apart_from_a_known_zero(ch):
    found = cost_read(ch, PRICED)
    assert (found["n0"], found["u0"], found["n1"], found["u1"]) == (1, 0, 2, 1)
    assert (found["k0"], found["k1"]) == (100, 200)
    project = SimpleNamespace(id=PRICED)
    metric = {"type": "system_metric", "id": "cost"}
    result = decompose.build(project, metric, BEFORE, AFTER, None, run=run_on(ch))
    # The provider's zero is a known cost; the side with an unknown price has
    # none, and so no change and no factors.
    assert result["before"] == 0.0
    assert result["after"] is None and result["delta"] is None
    assert result["factors"] is None
    assert result["traces"] == {"before": 1, "after": 2}


def test_cost_windows_keep_their_fractional_seconds(ch):
    found = cost_read(ch, FRACTION, SUBSECOND_BEFORE, SUBSECOND_AFTER)
    # Before: f2 only. After: f8 and f16. f1, f4 and f32 fall outside.
    assert sums(found) == pytest.approx((1, 2.0, 1, 2, 24.0, 2))


def test_mean_score_sums_are_numbers_on_a_side_without_rows(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_decompose.eval_segments_query(
        PROJECT, str(SCORE_CONFIG), SCORE, BEFORE, AFTER, "service_name"
    )
    # The errored (billing, after) and pending (search, before) scores of 1.0
    # are left out.
    assert segments(ch, query) == [
        (1, "billing", 1, 50.0, 1, 25.0),
        (1, "search", 0, 0.0, 1, 75.0),
    ]
