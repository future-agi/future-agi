"""The comparison statement runs on a real ClickHouse: an eval scored on a trace
whose root span is not the LLM span is split by the prompt version that LLM
span ran, not "(not set)"; spans of other projects and eval rows of other
configs or outside the window stay out of both groups; an eval row with no
span of the project stays in the metric's whole only; each side carries its
spans' errors, cost, root-span latency, LLM and tool calls and output
tokens; an empty peer list still binds; a score eval counts
each finite score in points and leaves out NaN and infinite scores; eval rows
with no trace, as a session eval writes them, come as one row of their own.
Each span counts once at its newest live version, a wrapper that repeats its
LLM span's usage adds no tokens, a child that outlasts its root does not set
the trace's latency, of two roots the earliest does, and the most frequent
sets on each side fit within the balance rows."""

from __future__ import annotations

import math
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from clickhouse_driver.errors import ServerException

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL, SCORE
from tracer.services.clickhouse.read_budget import (
    is_clickhouse_api_read_unavailable_error,
)
from tracer.services.clickhouse.v2.query_builders import (
    why_compare,
    why_events,
    why_series,
)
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

# The columns these statements read, under the production storage key.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
    service_name String DEFAULT '',
    start_time DateTime64(6, 'UTC'),
    trace_id String,
    id String,
    parent_span_id String DEFAULT '',
    name String DEFAULT '',
    prompt_version_id Nullable(UUID),
    status String DEFAULT 'OK',
    model String DEFAULT '',
    provider String DEFAULT '',
    cost Float64 DEFAULT 0,
    latency_ms Nullable(Int32),
    completion_tokens Nullable(Int32),
    prompt_tokens Nullable(Int32),
    total_tokens Nullable(Int32),
    attrs_string Map(String, String),
    release LowCardinality(String) DEFAULT '',
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
"""


def span(
    trace,
    span_id,
    kind,
    *,
    parent="",
    version=None,
    status="OK",
    model="",
    cost=0.0,
    latency=0,
    tokens=0,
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
        latency,
        tokens,
    )


SPANS = [
    # The root is an agent span; the LLM span under it ran the new version.
    span(T_NEW, "a", "agent", latency=900),
    span(
        T_NEW,
        "aa",
        "llm",
        parent="a",
        version=NEW,
        model="gpt-5",
        cost=0.5,
        latency=800,
        tokens=40,
    ),
    # A tool call with no latency or tokens recorded.
    span(T_NEW, "ab", "tool", parent="a", latency=None, tokens=None),
    span(T_OLD, "b", "chain", latency=500),
    span(
        T_OLD,
        "bb",
        "llm",
        parent="b",
        version=OLD,
        model="gpt-4o",
        status="ERROR",
        cost=0.25,
        latency=400,
        tokens=10,
    ),
    span(
        T_ROOT,
        "c",
        "llm",
        version=OLD,
        model="gpt-4o",
        cost=0.125,
        latency=300,
        tokens=20,
    ),
    span(
        T_ELSEWHERE,
        "d",
        "llm",
        version=NEW,
        model="gpt-5",
        cost=4.0,
        latency=7000,
        tokens=700,
    ),
]
SPAN_COLUMNS = (
    "INSERT INTO spans (project_id, observation_type, start_time,"
    " trace_id, id, parent_span_id, prompt_version_id, status, model,"
    " provider, cost, latency_ms, completion_tokens) VALUES"
)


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


def scored(n, trace, value, error=0, status="completed"):
    return (uuid.UUID(int=n), trace, SCORE_CONFIG, value, error, status, H0, 1)


# A score eval on the same traces, with a NaN and an infinite score, and
# scores on an errored and a pending row.
SCORE_ROWS = [
    scored(30, T_NEW, 0.5),
    scored(31, T_OLD, 0.25),
    scored(32, T_ROOT, 0.75),
    scored(33, T_NEW, math.inf),
    scored(34, T_OLD, math.nan),
    scored(35, T_NEW, 1.0, error=1),
    scored(36, T_OLD, 1.0, status="pending"),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_compare_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(SPAN_COLUMNS, SPANS)
            client.execute(EVAL_DDL)
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_bool, error, deleted, created_at,"
                " _peerdb_version) VALUES",
                EVAL_ROWS,
            )
            client.execute(
                "INSERT INTO tracer_eval_logger (id, trace_id,"
                " custom_eval_config_id, output_float, error, status, created_at,"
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
            client.execute(SPAN_COLUMNS, SPANS)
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
    """Each group's balance row, keyed by ``had``."""
    return {
        row["had"]: tuple(row[key] for key in keys) for row in rows if row["member"]
    }


def outside(rows, *keys):
    return [tuple(row[key] for key in keys) for row in rows if not row["member"]]


def own_lane(rows):
    return sorted(
        (had, level, n)
        for row in rows
        for level, with_n, without_n in row["side_levels"]
        for had, n in [(1, with_n), (0, without_n)]
        if n
    )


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
        1: (0.0, 3.0, 0.5),
        0: (1.0, 3.0, 0.375),
    }
    # Each trace's root span latency, its LLM and tool spans and its output
    # tokens; the tool span's missing latency and tokens count as 0.
    assert by_side(rows, "l_sum", "r_sum", "g_sum", "o_sum", "t_sum") == {
        1: (900.0, 1.0, 1.0, 40.0, 1.0),
        0: (800.0, 2.0, 2.0, 30.0, 0.0),
    }
    assert own_lane(rows) == [(0, str(OLD), 2), (1, str(NEW), 1)]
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
    # NaN and infinite scores are left out, so every sum stays finite; so are
    # the errored and pending rows' scores.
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
    # The old-version traces have 3 spans, one an error; the new one 3 spans.
    assert by_side(rows, "traces", "m_sum", "y_sum", "ym_sum") == {
        1: (2, 3.0, 100.0, 200.0),
        0: (1, 3.0, 0.0, 0.0),
    }
    assert by_side(rows, "e_sum", "s_sum", "c_sum") == {
        1: (1.0, 3.0, 0.375),
        0: (0.0, 3.0, 0.5),
    }
    assert by_side(rows, "l_sum", "r_sum", "g_sum", "o_sum", "t_sum") == {
        1: (800.0, 2.0, 2.0, 30.0, 0.0),
        0: (900.0, 1.0, 1.0, 40.0, 1.0),
    }
    assert own_lane(rows) == [
        (0, "openai/gpt-5", 1),
        (1, "openai/gpt-4o", 2),
    ]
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


# Each case of the runs fixture is a project of its own, so each comparison
# reads one case.
TOKENS, LATENCY, VERSIONS, SETS, WIDE, ROOTS = (
    uuid.UUID(f"00000000-0000-4000-8000-0000000000c{n}") for n in range(6)
)
WIDE_VERSIONS = [uuid.UUID(f"00000000-0000-4000-8000-0000000002{n}0") for n in range(4)]
ERROR_RATE = {"type": "system_metric", "id": "error_rate"}
GPT_5 = {"kind": "model", "value": "openai/gpt-5"}
# Output tokens, prompt tokens and cost.
USAGE = (50, 30, 0.125)
RUN_COLUMNS = (
    "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
    " parent_span_id, prompt_version_id, status, model, provider, cost,"
    " latency_ms, completion_tokens, prompt_tokens, total_tokens, attrs_string,"
    " is_deleted, _version) VALUES"
)


def run_span(
    project,
    trace,
    span_id,
    kind,
    *,
    parent="",
    model="",
    version=None,
    status="OK",
    latency=0,
    usage=(0, 0, 0.0),
    attrs=None,
    deleted=0,
    revision=1,
    at=H0,
):
    completion, prompt_tokens, cost = usage
    return (
        project,
        kind,
        at,
        trace,
        span_id,
        parent,
        version,
        status,
        model,
        "openai" if model else "",
        cost,
        latency,
        completion,
        prompt_tokens,
        completion + prompt_tokens,
        attrs or {},
        deleted,
        revision,
    )


RUNS = [
    # An agent wrapper that repeats its one LLM span's usage, and an LLM span
    # with the same usage and no wrapper.
    run_span(
        TOKENS,
        "w",
        "w",
        "agent",
        usage=USAGE,
        attrs={"gen_ai.operation.name": "invoke_agent"},
    ),
    run_span(TOKENS, "w", "wl", "llm", parent="w", model="gpt-5", usage=USAGE),
    run_span(TOKENS, "u", "u", "llm", model="gpt-4o", usage=USAGE),
    # A root agent span whose LLM child outlasts it, a trace whose root span
    # is not in the window, and a trace whose root is its LLM span.
    run_span(LATENCY, "r", "r", "agent", latency=100),
    run_span(LATENCY, "r", "rl", "llm", parent="r", model="gpt-5", latency=700),
    run_span(LATENCY, "o", "ol", "llm", parent="gone", model="gpt-5", latency=500),
    run_span(LATENCY, "k", "k", "llm", model="gpt-4o", latency=300),
    # A trace with two root spans: the one that started first has the larger
    # id and the shorter latency.
    run_span(ROOTS, "q", "q2", "llm", model="gpt-5", latency=200),
    run_span(ROOTS, "q", "q1", "agent", latency=600, at=H0 + timedelta(minutes=1)),
    # An errored LLM span, a tool span and an LLM span; each is written again
    # below, the last one as deleted.
    run_span(VERSIONS, "v", "v", "llm", model="gpt-5", status="ERROR"),
    run_span(VERSIONS, "v", "vt", "tool", parent="v"),
    run_span(VERSIONS, "v", "vx", "llm", parent="v", model="gpt-5"),
    run_span(VERSIONS, "n", "n", "llm", model="gpt-4o"),
    # A trace that ran both models, one that ran the candidate only and one
    # that ran the other model only.
    run_span(SETS, "m1", "m1a", "llm", model="gpt-5"),
    run_span(SETS, "m1", "m1b", "llm", model="gpt-4o"),
    run_span(SETS, "m2", "m2", "llm", model="gpt-5"),
    run_span(SETS, "m3", "m3", "llm", model="gpt-4o"),
    # Every pairing of four models and four versions of one template.
    *(
        run_span(
            WIDE,
            f"t{m}{v}",
            f"t{m}{v}",
            "llm",
            model=f"m{m}",
            version=WIDE_VERSIONS[v],
        )
        for m in range(4)
        for v in range(4)
    ),
]
# The newer versions, written as parts of their own.
REVISIONS = [
    run_span(VERSIONS, "v", "v", "llm", model="gpt-5", revision=2),
    run_span(VERSIONS, "v", "vt", "tool", parent="v", revision=2),
    run_span(
        VERSIONS, "v", "vx", "llm", parent="v", model="gpt-5", deleted=1, revision=2
    ),
]


@pytest.fixture(scope="module")
def ch_runs():
    with _ch_test_owned_database("test_why_compare_runs_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            # Keep each version a row of its own, as before a merge.
            client.execute("SYSTEM STOP MERGES spans")
            client.execute(RUN_COLUMNS, RUNS)
            client.execute(RUN_COLUMNS, REVISIONS)
            yield client


def test_a_wrapper_that_repeats_its_llm_usage_adds_no_output_tokens(ch_runs):
    rows = run(
        ch_runs, why_compare.compare_query(TOKENS, ERROR_RATE, *WINDOW, GPT_5, [])
    )
    # The wrapped trace and the plain one used the same 50 output tokens.
    assert by_side(rows, "traces", "o_sum", "g_sum") == {
        1: (1, 50.0, 1.0),
        0: (1, 50.0, 1.0),
    }


def test_a_trace_latency_is_its_root_spans(ch_runs):
    rows = run(
        ch_runs, why_compare.compare_query(LATENCY, ERROR_RATE, *WINDOW, GPT_5, [])
    )
    # The root's 100 ms, not its child's 700; the trace with no root in the
    # window adds neither latency nor a rooted trace.
    assert by_side(rows, "traces", "l_sum", "r_sum") == {
        1: (2, 100.0, 1.0),
        0: (1, 300.0, 1.0),
    }


def test_of_two_root_spans_the_earliest_sets_the_latency(ch_runs):
    rows = run(
        ch_runs, why_compare.compare_query(ROOTS, ERROR_RATE, *WINDOW, GPT_5, [])
    )
    # The first root's 200 ms, not the later root's 600; one rooted trace.
    assert by_side(rows, "traces", "l_sum", "r_sum") == {1: (1, 200.0, 1.0)}


def test_each_span_counts_once_at_its_newest_live_version(ch_runs):
    physical = ch_runs.execute(
        "SELECT count() FROM spans WHERE project_id = %(project)s",
        {"project": VERSIONS},
    )
    # Every version is still a row of its own.
    assert physical == [(7,)]
    rows = run(
        ch_runs, why_compare.compare_query(VERSIONS, ERROR_RATE, *WINDOW, GPT_5, [])
    )
    # The explained rate counts the same stored rows as the hourly series.
    assert by_side(rows, "m_sum", "y_sum") == {1: (6.0, 100.0), 0: (1.0, 0.0)}
    (point,) = run(
        ch_runs, why_series.system_series_query(VERSIONS, "error_rate", *WINDOW, "hour")
    )
    items = sum(row["m_sum"] for row in rows)
    assert point["units"] == items
    assert point["value"] == pytest.approx(sum(row["y_sum"] for row in rows) / items)
    # The LLM span's newer version is not in error, the tool span counts
    # once and the deleted LLM span not at all.
    assert by_side(rows, "s_sum", "e_sum", "g_sum", "t_sum") == {
        1: (2.0, 0.0, 1.0, 1.0),
        0: (1.0, 0.0, 1.0, 0.0),
    }


def test_error_rate_groups_traces_by_their_first_live_day(ch_runs):
    project = uuid.UUID(int=703)
    next_day = H0 + timedelta(days=1)
    ch_runs.execute(
        RUN_COLUMNS,
        [
            run_span(project, "with", "early", "tool", deleted=1),
            run_span(project, "with", "a", "llm", model="gpt-5", at=next_day),
            run_span(project, "without", "b", "llm", model="gpt-4o", at=next_day),
            run_span(project, "apart", "c", "llm", model="gpt-5", deleted=1),
        ],
    )
    query = why_compare.compare_query(
        project, ERROR_RATE, WINDOW[0], next_day + timedelta(hours=1), GPT_5, []
    )
    rows = run(ch_runs, query)
    assert len(rows) == 3
    assert {r["day"].date() for r in rows if r["member"]} == {next_day.date()}
    assert own_lane(rows) == [(0, "openai/gpt-4o", 1), (1, "openai/gpt-5", 1)]
    assert by_side(rows, "m_sum", "s_sum") == {1: (2.0, 1.0), 0: (1.0, 1.0)}
    ((day, items),) = outside(rows, "day", "m_sum")
    assert (day.date(), items) == (H0.date(), 1.0)


def test_each_cell_says_how_many_items_each_hour_held(ch_runs):
    """The items by hour, in either group or neither, and of them those of
    the traces that ran the candidate or the model it took the place of."""
    project = uuid.UUID(int=708)
    later = H0 + timedelta(hours=1)
    ch_runs.execute(
        RUN_COLUMNS,
        [
            run_span(project, "old", "a", "llm", model="gpt-4o"),
            run_span(project, "new", "b", "llm", model="gpt-5", at=later),
            run_span(project, "new", "c", "tool", parent="b", at=later),
            # Another agent's model, and a trace that names none.
            run_span(project, "job", "d", "llm", model="gpt-4.1", at=later),
            run_span(project, "none", "e", "tool"),
        ],
    )
    first, second = (int(at.replace(tzinfo=UTC).timestamp()) for at in (H0, later))

    def read(candidate, key):
        query = why_compare.compare_query(project, ERROR_RATE, *WINDOW, candidate, [])
        return {
            (row["member"], row["had"]): tuple(list(part) for part in row[key])
            for row in run(ch_runs, query)
        }

    switched = {**GPT_5, "replaces": "openai/gpt-4o"}
    assert read(switched, "item_hours") == {
        (1, 1): ([second], [2]),
        (1, 0): ([first, second], [1, 1]),
        (0, 0): ([first], [1]),
    }
    assert read(switched, "own_hours") == {
        (1, 1): ([second], [2]),
        (1, 0): ([first], [1]),
        (0, 0): ([], []),
    }
    # With no model named as replaced, every trace of a group counts.
    assert read(GPT_5, "own_hours")[1, 0] == ([first, second], [1, 1])
    # A model first seen after the candidate is in neither group, but its
    # traces still count in the whole.
    before_it = read({**switched, "later": ["openai/gpt-4.1"]}, "item_hours")
    assert before_it == {
        (1, 1): ([second], [2]),
        (1, 0): ([first], [1]),
        (0, 0): ([first, second], [1, 1]),
    }


def test_the_hours_of_what_came_after_a_candidate_are_its_own_lanes(ch_runs):
    """An hour each on what the candidate replaced, on the candidate and on
    what came after it, when another agent's trace ran too: the last hour is
    the candidate's lane's as well, but for that other trace. A later model
    that ran before the candidate too is in the without group."""
    project = uuid.UUID(int=709)
    third = uuid.UUID("00000000-0000-4000-8000-0000000000f3")
    at = [H0 + timedelta(hours=offset) for offset in (-1, 0, 1)]
    ran = [
        ("replaced", at[0], OLD, "gpt-4o", "1.8"),
        ("candidate", at[1], NEW, "gpt-5", "1.9"),
        ("after", at[2], third, "gpt-5.2", "2.0"),
        ("job", at[2], None, "gpt-4.1", ""),
    ]
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
        " prompt_version_id, model, provider, release) VALUES",
        [
            (project, "llm", start, trace, trace, version, model, "openai", release)
            for trace, start, version, model, release in ran
        ],
    )
    first, second, last = (int(hour.replace(tzinfo=UTC).timestamp()) for hour in at)

    def read(candidate):
        query = why_compare.compare_query(project, ERROR_RATE, *WINDOW, candidate, [])
        return {
            (row["member"], row["had"]): (list(row["own_hours"][0]), row["m_sum"])
            for row in run(ch_runs, query)
        }

    later = ["openai/gpt-5.2"]
    switched = {**GPT_5, "replaces": "openai/gpt-4o", "successors": later}
    assert read({**switched, "later": later}) == {
        (1, 1): ([second], 1.0),
        (1, 0): ([first], 2.0),
        (0, 0): ([last], 1.0),
    }
    assert read(switched) == {(1, 1): ([second], 1.0), (1, 0): ([first, last], 3.0)}
    alike = {
        (1, 1): ([second], 1.0),
        (1, 0): ([first], 1.0),
        (0, 0): ([last], 2.0),
    }
    assert read({**prompt([OLD]), "later": [str(third)]}) == alike
    release = {"kind": "release", "value": "1.9", "later": ["2.0"]}
    assert read(release) == alike


def test_a_trace_that_names_no_provider_ran_the_same_model(ch_runs):
    project = uuid.UUID(int=711)
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
        " model, provider) VALUES",
        [
            (project, "llm", H0, trace, trace, name, provider)
            for trace, name, provider in (
                ("named", "gpt-5", "openai"),
                ("bare", "gpt-5", ""),
                ("other", "gpt-4o", "openai"),
            )
        ],
    )
    query = why_compare.compare_query(project, ERROR_RATE, *WINDOW, GPT_5, [])
    assert by_side(run(ch_runs, query), "traces") == {1: (2,), 0: (1,)}


@pytest.mark.parametrize("before", [H0, H0 - timedelta(days=5)])
def test_a_model_two_providers_serve_is_not_guessed_without_one(ch_runs, before):
    """Two traces name gpt-5 alone, and it ran at OpenAI and at Azure, also
    where OpenAI's last trace came before the window: they ran neither
    provider's, so they are not among the traces with the candidate, nor among
    those of its lane, nor left out as a later model's."""
    project = uuid.uuid4()
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
        " model, provider) VALUES",
        [
            (project, "llm", at, trace, trace, name, provider)
            for trace, at, name, provider in (
                ("azure", H0, "gpt-5", "azure"),
                ("openai", before, "gpt-5", "openai"),
                ("bare", H0, "gpt-5", ""),
                ("bare2", H0, "gpt-5", ""),
                ("other", H0, "gpt-4o", "openai"),
            )
        ],
    )

    def read(candidate):
        query = why_compare.compare_query(project, ERROR_RATE, *WINDOW, candidate, [])
        return {
            (row["member"], row["had"]): (row["traces"], sum(row["own_hours"][1]))
            for row in run(ch_runs, query)
        }

    azure = {"kind": "model", "value": "azure/gpt-5"}
    rest = 3 + (before == H0)
    assert read(azure) == {(1, 1): (1, 1), (1, 0): (rest, rest)}
    # Of its lane are its own trace and the one of the model it replaced.
    switched = {**azure, "replaces": "openai/gpt-4o"}
    assert read(switched) == {(1, 1): (1, 1), (1, 0): (rest, 1)}
    # Azure's came after gpt-4o: its trace alone is left out.
    first = {"kind": "model", "value": "openai/gpt-4o", "later": ["azure/gpt-5"]}
    assert read(first)[0, 0] == (1, 1)


def test_an_evals_rows_are_counted_by_the_hour_they_were_scored(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    query = why_compare.compare_query(PROJECT, METRIC, *WINDOW, prompt([OLD]), [])
    hour = int(H0.replace(tzinfo=UTC).timestamp())
    counted = {
        (row["member"], row["had"]): tuple(list(part) for part in row["item_hours"])
        for row in run(ch, query)
    }
    # The row on another project's trace is in neither group.
    assert counted == {
        (1, 1): ([hour], [1]),
        (1, 0): ([hour], [2]),
        (0, 0): ([hour], [1]),
    }


def test_the_sides_are_keyed_by_each_traces_set_of_models(ch_runs):
    rows = run(ch_runs, why_compare.compare_query(SETS, ERROR_RATE, *WINDOW, GPT_5, []))
    assert by_side(rows, "traces") == {1: (2,), 0: (1,)}
    assert own_lane(rows) == [
        (0, "openai/gpt-4o", 1),
        (1, "openai/gpt-4o, openai/gpt-5", 1),
        (1, "openai/gpt-5", 1),
    ]


def test_the_sides_share_the_balance_rows(ch_runs):
    candidate = {
        "kind": "prompt",
        "value": str(WIDE_VERSIONS[0]),
        "peers": [str(version) for version in WIDE_VERSIONS[1:]],
    }
    query = why_compare.compare_query(
        WIDE, ERROR_RATE, *WINDOW, candidate, [why_compare.MODEL]
    )
    rows = run(ch_runs, query)
    assert len(rows) == 8
    assert sorted((row["had"], row["traces"]) for row in rows) == [
        *[(0, 3)] * 4,
        *[(1, 1)] * 4,
    ]
    assert own_lane(rows) == sorted(
        [(1, str(WIDE_VERSIONS[0]), 4)]
        + [(0, str(version), 4) for version in WIDE_VERSIONS[1:]]
    )


def test_paired_models_and_versions_fit_the_balance_row_budget(ch_runs):
    project = uuid.UUID(int=701)
    versions = [uuid.UUID(int=n + 1) for n in range(16)]
    candidate = {
        "kind": "prompt",
        "value": str(versions[0]),
        "peers": [str(version) for version in versions[1:]],
    }
    # Each version ran a different model. On the second day only one side ran.
    spans = [
        run_span(project, str(n), "a", "llm", version=version, model=f"m{n}")
        for n, version in enumerate(versions)
    ]
    spans.extend(
        run_span(
            project,
            f"later-{n}",
            "a",
            "llm",
            version=versions[-1],
            model="m15",
            at=H0 + timedelta(days=1),
        )
        for n in range(20)
    )
    ch_runs.execute(RUN_COLUMNS, spans)
    query, params = why_compare.compare_query(
        project, ERROR_RATE, WINDOW[0], H0 + timedelta(days=2), candidate, ["model"]
    )
    rows = run(ch_runs, (query, {**params, "result_rows": 17}))
    assert len(rows) == 17
    assert own_lane(rows) == [
        *((0, str(version), 1) for version in versions[1:11]),
        (1, str(versions[0]), 1),
    ]
    assert sum(r["traces"] for r in rows if r["day"].date() == H0.date()) == 16


def test_comparison_reads_only_usage_attributes_on_a_wide_window(ch_runs):
    project = uuid.UUID(int=702)
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
        "model, completion_tokens, attrs_string) "
        "SELECT toUUID(%(project)s), 'llm', %(at)s, toString(number), 'a', "
        "if(modulo(number, 2) = 0, 'a', 'b'), 3, "
        "map('description', repeat('x', 2048)) FROM numbers(65536)",
        {"project": str(project), "at": H0},
    )
    query, params = why_compare.compare_query(
        project, ERROR_RATE, *WINDOW, {"kind": "model", "value": "a"}, []
    )
    # The attribute values alone total 128 MiB.
    rows = run(ch_runs, (query, {**params, "read_bytes": 48 * 1024**2}))
    assert by_side(rows, "traces", "o_sum") == {
        1: (32768, 98304.0),
        0: (32768, 98304.0),
    }


def test_a_release_splits_traces_by_the_release_their_spans_name(ch_runs):
    project = uuid.UUID(int=706)
    # Two traces on the new release (on two models), one on the release
    # before, and one whose spans name no release.
    spans = []
    for trace, release, model in (
        ("r1", "agent-1.9", "gpt-5"),
        ("r2", "agent-1.9", "gpt-4o"),
        ("r3", "agent-1.8", "gpt-4o"),
        ("r4", "", "gpt-4o"),
    ):
        spans.append((project, "agent", H0, trace, "a", "", "", release))
        spans.append((project, "llm", H0, trace, "b", model, "openai", release))
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id,"
        " id, model, provider, release) VALUES",
        spans,
    )
    candidate = {"kind": why_compare.RELEASE, "value": "agent-1.9"}
    query = why_compare.compare_query(
        project, ERROR_RATE, *WINDOW, candidate, [why_compare.MODEL]
    )
    rows = run(ch_runs, query)
    traces: dict[tuple[int, int], int] = {}
    for row in rows:
        key = (row["member"], row["had"])
        traces[key] = traces.get(key, 0) + row["traces"]
    # A trace with no release is in neither group.
    assert traces == {(1, 1): 2, (1, 0): 1, (0, 0): 1}
    assert own_lane(rows) == [(0, "agent-1.8", 1), (1, "agent-1.9", 2)]
    # Balanced on the model the traces' LLM spans ran.
    models = {row["model_set"] for row in rows if row["member"] and row["had"]}
    assert models == {"openai/gpt-5", "openai/gpt-4o"}


def test_a_model_comparison_does_not_work_out_older_rows_releases():
    """Rows stored before the ``release`` column take it from their
    attributes at read time. A model comparison answers without it: on a
    table with no such column, and within a budget the attributes exceed."""
    project = uuid.UUID(int=707)
    with _ch_test_owned_database("test_why_compare_older_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute("ALTER TABLE spans DROP COLUMN release")
            client.execute(
                "INSERT INTO spans (project_id, observation_type, start_time,"
                " trace_id, id, model, attrs_string) "
                "SELECT toUUID(%(project)s), 'llm', %(at)s, toString(number), 'a',"
                " if(modulo(number, 2) = 0, 'a', 'b'), map('service.version',"
                " toString(modulo(number, 2)), 'description', repeat('x', 2048))"
                " FROM numbers(65536)",
                {"project": str(project), "at": H0},
            )

            def compared(kind, value):
                candidate = {"kind": kind, "value": value}
                query, params = why_compare.compare_query(
                    project, ERROR_RATE, *WINDOW, candidate, []
                )
                # The attribute values alone total 128 MiB.
                return run(client, (query, {**params, "read_bytes": 48 * 1024**2}))

            sides = {1: (32768,), 0: (32768,)}
            assert by_side(compared("model", "a"), "traces") == sides
            client.execute(
                "ALTER TABLE spans ADD COLUMN release LowCardinality(String)"
                " DEFAULT attrs_string['service.version']"
            )
            assert by_side(compared("model", "a"), "traces") == sides
            # A release comparison needs those values, so it says it is over.
            with pytest.raises(ServerException) as over:
                compared(why_compare.RELEASE, "1")
            assert is_clickhouse_api_read_unavailable_error(over.value)


def test_the_speech_read_takes_voice_spans_by_their_keys_alone(ch_runs):
    project = uuid.UUID(int=705)
    # Wide spans with no voice attribute: their values alone total 8 MiB.
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id, "
        "attrs_string) "
        "SELECT toUUID(%(project)s), 'llm', %(at)s, toString(number), 'a', "
        "map('description', repeat('x', 2048)) FROM numbers(4096)",
        {"project": str(project), "at": H0},
    )
    voice = []
    for n, name in enumerate(["nova-3"] * 3 + ["nova-3-medical"] * 2):
        attrs = {why_events.STT_MODEL: name, why_events.STT_PROVIDER: "deepgram"}
        voice.append((project, "conversation", H0, f"v{n}", "c", attrs, 0))
    # A deleted call counts for nothing.
    gone = {why_events.STT_MODEL: "nova-2", why_events.STT_PROVIDER: "deepgram"}
    voice.append((project, "conversation", H0, "gone", "c", gone, 1))
    ch_runs.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id,"
        " id, attrs_string, is_deleted) VALUES",
        voice,
    )
    query, params = why_events.speech_ramp_query(project, *WINDOW)
    # The keys find the calls first: the wide values are never read.
    rows = run(ch_runs, (query, {**params, "read_bytes": 2 * 1024**2}))
    found = sorted((row["stt"], row["stt_provider"], row["n"]) for row in rows)
    assert found == [("nova-3", "deepgram", 3), ("nova-3-medical", "deepgram", 2)]
