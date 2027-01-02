"""The behaviour statements run on a real ClickHouse: each trace's versions come
from its LLM spans, not its root; a trace that ran both versions is on the
candidate's side; its tool calls, spans, errors, LLM calls and output tokens
add up per side; another project's spans, spans outside the window and
soft-deleted spans stay out; a span stored twice counts once, by its newest
copy, and a span deleted after it was stored live stays out; each side's path
is its root span's direct children and the tool calls under them in start
order, cut past the step cap and marked truncated, each step with its median
time; the result row cap holds
the rows a statement returns, not its per-trace rows; runs pair only within
one day and cell, by the hash of their trace ids; an eval flips a run on each
target's newest score, however late it came; a copy moved across a
partial-hour edge still replaces the one before; a transcript reads only the
given traces' live LLM and tool spans, in start order, their text cut; a
summary of more than the minimum pairs counts flips and quotes a worse pair;
and a pair keeps when the first stored copy of a span of its runs arrived,
however late the span was updated, so the retention sweep retires it by that
time."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2.query_builders import why_behaviour
from tracer.services.why import behaviour, pairs
from tracer.services.why.lanes import utc
from tracer.tests.test_why_series_ch25 import EVAL_DDL

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-000000000201")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000202")
THIRD = uuid.UUID("00000000-0000-4000-8000-000000000203")
SCORED = uuid.UUID("00000000-0000-4000-8000-000000000204")
CELLS = uuid.UUID("00000000-0000-4000-8000-000000000205")
CELLS_REVERSED = uuid.UUID("00000000-0000-4000-8000-000000000206")
MANY = uuid.UUID("00000000-0000-4000-8000-000000000207")
TIMED = uuid.UUID("00000000-0000-4000-8000-000000000208")
ARRIVALS = uuid.UUID("00000000-0000-4000-8000-000000000209")
JUDGE = uuid.UUID("00000000-0000-4000-8000-0000000002c1")
H0 = datetime(2026, 11, 30, 10)
OLD = uuid.UUID("00000000-0000-4000-8000-000000000211")
NEW = uuid.UUID("00000000-0000-4000-8000-000000000212")
UNRELATED = uuid.UUID("00000000-0000-4000-8000-000000000213")
WINDOW = (H0 - timedelta(hours=1), H0 + timedelta(hours=2))
DAY = "2026-11-30"
DAY_BEFORE = "2026-11-29"

# The columns these statements read, under the production engine and sort key.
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
    completion_tokens Int32 DEFAULT 0,
    latency_ms Int32 DEFAULT 0,
    trace_session_id Nullable(UUID),
    input String DEFAULT '',
    output String DEFAULT '',
    is_deleted UInt8 DEFAULT 0,
    created_at DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC'),
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
PRIMARY KEY (project_id, observation_type, service_name, toStartOfHour(start_time))
ORDER BY (project_id, observation_type, service_name, toStartOfHour(start_time),
    trace_id, id)
"""


def span(
    trace,
    span_id,
    kind,
    name,
    *,
    minute=0,
    parent="",
    version=None,
    status="OK",
    model="",
    tokens=0,
    deleted=0,
    project=PROJECT,
    at=H0,
):
    provider = "openai" if model.startswith("gpt") else ""
    return (
        project,
        kind,
        at + timedelta(minutes=minute),
        trace,
        span_id,
        parent,
        name,
        version,
        status,
        model,
        provider,
        tokens,
        deleted,
    )


def llm(trace, span_id, version, model, tokens, **fields):
    """An LLM span named think."""
    return span(
        trace,
        span_id,
        "llm",
        "think",
        version=version,
        model=model,
        tokens=tokens,
        **fields,
    )


def long_run(trace, children):
    """A run of the old version in the third project under an agent root, with
    ``children`` direct children: think, then tool spans s2 onwards."""
    root = f"{trace}-0"
    first = f"{trace}-1"
    return [
        span(trace, root, "agent", "agent", project=THIRD),
        llm(trace, first, OLD, "gpt-4o", 1, minute=1, parent=root, project=THIRD),
        *(
            span(
                trace,
                f"{trace}-{step}",
                "tool",
                f"s{step}",
                minute=step,
                parent=root,
                project=THIRD,
            )
            for step in range(2, children + 1)
        ),
    ]


SPANS = [
    # The new version, under an agent root: search, think, search, reply, with
    # a fetch under think, a soft-deleted tool span and a live one deleted
    # later (in COPIES).
    span("t1", "a", "agent", "agent"),
    span("t1", "a1", "tool", "search", minute=1, parent="a"),
    llm("t1", "a2", NEW, "gpt-5", 30, minute=2, parent="a"),
    span("t1", "a21", "tool", "fetch", minute=3, parent="a2"),
    span("t1", "a3", "tool", "search", minute=4, parent="a"),
    span("t1", "a4", "chain", "reply", minute=5, parent="a"),
    span("t1", "a5", "tool", "dropped", minute=6, parent="a", deleted=1),
    span("t1", "a6", "tool", "retry", minute=7, parent="a"),
    # The old version under a chain root, its LLM span errored.
    span("t2", "b", "chain", "agent"),
    span("t2", "b1", "tool", "search", minute=1, parent="b"),
    llm("t2", "b2", OLD, "gpt-4o", 20, minute=2, parent="b", status="ERROR"),
    span("t2", "b3", "tool", "reminder", minute=3, parent="b"),
    span("t2", "b4", "chain", "reply", minute=4, parent="b"),
    # The old version with the LLM span as root: no path.
    llm("t3", "c", OLD, "gpt-4o", 10),
    # Both versions: on the candidate's side.
    span("t4", "d", "agent", "agent"),
    llm("t4", "d1", OLD, "gpt-4o", 5, minute=1, parent="d"),
    llm("t4", "d2", NEW, "gpt-5", 5, minute=2, parent="d"),
    # Another template's version, on a model with no provider.
    llm("t5", "e", UNRELATED, "claude", 7),
    # Another project's trace, and a trace before the window.
    llm("t6", "f", NEW, "gpt-5", 0, project=OTHER),
    llm("t7", "g", NEW, "gpt-5", 0, at=H0 - timedelta(days=3)),
    # In the third project, runs with nine, ten and exactly eight children.
    *long_run("u1", 9),
    *long_run("u2", 10),
    *long_run("u3", 8),
    # Live before 11:30 and deleted by a copy moved past it (in COPIES): a
    # tool span, and a run of the new version.
    span("t9", "i", "tool", "lookup", minute=80),
    llm("t10", "j", NEW, "gpt-5", 3, minute=85),
]
# A project whose spans name their sessions: one session still spanned, and
# one whose only span is stored deleted.
PRESENT = uuid.UUID("00000000-0000-4000-8000-00000000020a")
SESSION_KEPT = uuid.UUID("00000000-0000-4000-8000-000000000301")
SESSION_GONE = uuid.UUID("00000000-0000-4000-8000-000000000302")
SESSION_SPANS = [
    (*span("s1", "s1-0", "agent", "agent", project=PRESENT), SESSION_KEPT),
    (*span("s2", "s2-0", "agent", "agent", project=PRESENT, deleted=1), SESSION_GONE),
]
# Later copies of five spans, in their own insert, each with its start moved
# within the same hour: t1's LLM span updated, t2's search with a corrected
# start, a tombstone over t1's live retry, and tombstones over t9's and t10's
# spans. Each keeps its first copy's sort key, so a merge would fold the two;
# merges are stopped (in ``ch``) and both copies stay stored. Read by their
# newest copy, none changes a sum or a path in the window.
COPIES = [
    (*llm("t1", "a2", NEW, "gpt-5", 30, minute=2.5, parent="a"), 2),
    (*span("t2", "b1", "tool", "search", minute=1.5, parent="b"), 2),
    (*span("t1", "a6", "tool", "retry", minute=7.5, parent="a", deleted=1), 2),
    (*span("t9", "i", "tool", "lookup", minute=100, deleted=1), 2),
    (*llm("t10", "j", NEW, "gpt-5", 3, minute=95, deleted=1), 2),
]
# A window that ends mid-hour, between those two copies of t9's and t10's spans.
EDGE = (H0 - timedelta(hours=1), H0 + timedelta(minutes=90))
COLUMNS = (
    "project_id, observation_type, start_time, trace_id, id, parent_span_id,"
    " name, prompt_version_id, status, model, provider, completion_tokens,"
    " is_deleted"
)
# A tool-only run, so no version and no model: its reply runs past the
# characters a transcript reads.
LONG_REPLY = "w" * (why_behaviour.MAX_TEXT_CHARS + 9)
WORDY = [(*span("t8", "h", "tool", "lookup"), LONG_REPLY)]
TIMED_COLUMNS = f"{COLUMNS}, latency_ms"


def timed_run(trace, version, model, think_ms, search_ms):
    """A run in the timed project: an agent root, an LLM call that took
    ``think_ms``, then a search that took ``search_ms``."""
    root = f"{trace}-0"
    child = {"parent": root, "project": TIMED}
    think = llm(trace, f"{trace}-1", version, model, 5, minute=1, **child)
    search = span(trace, f"{trace}-2", "tool", "search", minute=2, **child)
    return [
        (*span(trace, root, "agent", "agent", project=TIMED), 0),
        (*think, think_ms),
        (*search, search_ms),
    ]


# Three runs of the new version and two of the old, all on one path.
TIMED_SPANS = [
    *timed_run("n1", NEW, "gpt-5", 1000, 100),
    *timed_run("n2", NEW, "gpt-5", 2000, 300),
    *timed_run("n3", NEW, "gpt-5", 3000, 200),
    *timed_run("o1", OLD, "gpt-4o", 500, 50),
    *timed_run("o2", OLD, "gpt-4o", 700, 70),
]


def trace_of(n):
    return uuid.UUID(int=0x300 + n)


def scored_run(n, version):
    """A run in the scored project, its trace id a UUID as the eval logger
    stores it: an agent root, a search, then an LLM call."""
    trace = str(trace_of(n))
    root = f"{trace}-0"
    child = {"parent": root, "project": SCORED}
    return [
        span(trace, root, "agent", "agent", project=SCORED),
        span(trace, f"{trace}-1", "tool", "search", minute=1, **child),
        llm(trace, f"{trace}-2", version, "gpt-5", 5, minute=2, **child),
    ]


# Runs 1 and 2 ran the old version, 3 to 5 the new one; none errored.
SCORED_SPANS = [
    *scored_run(1, OLD),
    *scored_run(2, OLD),
    *scored_run(3, NEW),
    *scored_run(4, NEW),
    *scored_run(5, NEW),
]


def score(n, run, passed, *, version=1, config=JUDGE, minute=30):
    return (
        uuid.UUID(int=0x400 + n),
        trace_of(run),
        config,
        passed,
        None,
        0,
        "completed",
        0,
        H0 + timedelta(minutes=minute),
        version,
    )


# Three days after the window.
LATE = 3 * 24 * 60
# The judge passed run 1, and run 2 three days after the window. It failed
# run 3, and failed run 4, then passed it under a new log row. Run 5 it never
# scored, and another eval failed it.
SCORES = [
    score(1, 1, 1),
    score(2, 2, 1, minute=LATE),
    score(3, 3, 0),
    score(4, 4, 0),
    score(6, 4, 1, minute=40),
    score(5, 5, 0, config=uuid.uuid4()),
]
# Run 3's re-score: the same log row as a pass, in a later stored copy. Made
# on the next day, in the next month's partition, so no merge folds it into
# the first copy.
RESCORE = [score(3, 3, 1, version=2, minute=24 * 60)]
# The eval table with the column that names the span a score is of.
SCORES_DDL = EVAL_DDL.replace(
    "    trace_id UUID,\n",
    "    trace_id UUID,\n    observation_span_id Nullable(String),\n",
)
SCORE_COLUMNS = (
    "id, trace_id, custom_eval_config_id, output_bool, output_float, error,"
    " status, deleted, created_at, _peerdb_version"
)


def cell_run(trace, version, service, at, *, project=CELLS, status="OK", said=""):
    """A run: an agent root in ``service``, a search, then an LLM call of
    ``version`` that replies ``said``."""
    root = f"{trace}-0"
    asked = json.dumps([{"role": "user", "content": f"Where is {trace}?"}])
    return [
        (project, "agent", service, at, trace, root, "", "agent", None, "OK", "", ""),
        (
            project,
            "tool",
            service,
            at + timedelta(minutes=1),
            trace,
            f"{trace}-1",
            root,
            "search",
            None,
            "OK",
            "",
            "Order found",
        ),
        (
            project,
            "llm",
            service,
            at + timedelta(minutes=2),
            trace,
            f"{trace}-2",
            root,
            "think",
            version,
            status,
            asked,
            said,
        ),
    ]


CELL_COLUMNS = (
    "project_id, observation_type, service_name, start_time, trace_id, id,"
    " parent_span_id, name, prompt_version_id, status, input, output"
)
# Three runs a side in one cell on one day, and runs that share all but the
# service (billing against shipping) or the day (returns) with the other side.
CELL_RUNS = [
    *((f"old-{n}", OLD, "support", H0) for n in range(3)),
    *((f"new-{n}", NEW, "support", H0) for n in range(3)),
    ("old-billing", OLD, "billing", H0),
    ("new-shipping", NEW, "shipping", H0),
    ("old-returns", OLD, "returns", H0),
    ("new-returns", NEW, "returns", H0 - timedelta(days=1)),
]
CELLS_WINDOW = (H0 - timedelta(days=1, hours=1), H0 + timedelta(hours=2))
# Twenty-two runs a side in one cell; five of the new version's errored.
ERRORED = {f"many-new-{n}" for n in range(5)}
MANY_RUNS = [
    row
    for n in range(22)
    for trace, version in ((f"many-old-{n}", OLD), (f"many-new-{n}", NEW))
    for row in cell_run(
        trace,
        version,
        "support",
        H0,
        project=MANY,
        status="ERROR" if trace in ERRORED else "OK",
        said="Sorry, that failed." if trace in ERRORED else "Your refund was sent.",
    )
]
# A retention cutoff a day after the window, and when the runs of the
# arrivals project arrived against it: r2's LLM span was first stored before
# the cutoff and stored again, updated, after it; r1's one span arrived after
# it too, though before r2's update.
CUTOFF = H0 + timedelta(days=1)
FIRST_ARRIVAL = H0 + timedelta(minutes=5)
LATE_ARRIVAL = H0 + timedelta(days=2)
UPDATED_ARRIVAL = H0 + timedelta(days=3)
ASKED = json.dumps([{"role": "user", "content": "Where is my refund?"}])
ARRIVAL_COLUMNS = f"{COLUMNS}, input, output, created_at"
# r1 ran the old version and r2 the new one. r2's update, in its own insert,
# has its start moved within the same hour, so it keeps the first copy's sort
# key; with merges stopped both copies stay stored.
ARRIVAL_SPANS = [
    (
        *llm("r1", "r1-1", OLD, "gpt-4o", 1, minute=1, project=ARRIVALS),
        ASKED,
        "Your refund was sent.",
        LATE_ARRIVAL,
    ),
    (
        *llm("r2", "r2-1", NEW, "gpt-5", 1, minute=2, project=ARRIVALS),
        ASKED,
        "Sorry, that failed.",
        FIRST_ARRIVAL,
    ),
]
ARRIVAL_UPDATES = [
    (
        *llm("r2", "r2-1", NEW, "gpt-5", 1, minute=2.5, project=ARRIVALS),
        ASKED,
        "Sorry, that failed again.",
        UPDATED_ARRIVAL,
        2,
    ),
]


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_behaviour_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            # Each later copy here keeps its first copy's sort key, so a merge
            # would fold the two: every stored copy stays a row of its own.
            client.execute("SYSTEM STOP MERGES spans")
            client.execute(f"INSERT INTO spans ({COLUMNS}) VALUES", SPANS)
            client.execute(
                f"INSERT INTO spans ({COLUMNS}, trace_session_id) VALUES",
                SESSION_SPANS,
            )
            client.execute(f"INSERT INTO spans ({COLUMNS}, _version) VALUES", COPIES)
            client.execute(f"INSERT INTO spans ({COLUMNS}, output) VALUES", WORDY)
            client.execute(f"INSERT INTO spans ({COLUMNS}) VALUES", SCORED_SPANS)
            client.execute(f"INSERT INTO spans ({TIMED_COLUMNS}) VALUES", TIMED_SPANS)
            cells = [
                row
                for trace, version, service, at in CELL_RUNS
                for row in cell_run(trace, version, service, at)
            ]
            reversed_cells = [(CELLS_REVERSED, *row[1:]) for row in cells][::-1]
            for rows in (cells, reversed_cells, MANY_RUNS):
                client.execute(f"INSERT INTO spans ({CELL_COLUMNS}) VALUES", rows)
            for rows, columns in (
                (ARRIVAL_SPANS, ARRIVAL_COLUMNS),
                (ARRIVAL_UPDATES, f"{ARRIVAL_COLUMNS}, _version"),
            ):
                client.execute(f"INSERT INTO spans ({columns}) VALUES", rows)
            assert "observation_span_id" in SCORES_DDL
            client.execute(SCORES_DDL)
            for rows in (SCORES, RESCORE):
                client.execute(
                    f"INSERT INTO tracer_eval_logger ({SCORE_COLUMNS}) VALUES", rows
                )
            yield client


def run(client, query):
    sql, params = query
    rows, columns = client.execute(sql, params, with_column_types=True)
    names = [name for name, _ in columns]
    return [dict(zip(names, row, strict=True)) for row in rows]


def prompt(peers):
    return {"kind": "prompt", "value": str(NEW), "peers": [str(p) for p in peers]}


def mapped(value):
    """A sumMap result as a name -> value dict."""
    names, values = value
    return dict(zip(names, values, strict=True))


KEYS = (
    "traces",
    "llm_sum",
    "llm_sq",
    "span_sum",
    "span_sq",
    "token_sum",
    "token_sq",
    "token_llm",
    "errored_sum",
)


def test_measures_add_up_per_side_from_the_llm_spans_versions(ch):
    rows = run(ch, why_behaviour.measures_query(PROJECT, *WINDOW, prompt([OLD])))
    days = {row["day"].replace(tzinfo=None) for row in rows}
    assert days == {datetime(2026, 11, 30)}
    sides = {row["had"]: row for row in rows}
    assert set(sides) == {0, 1}
    # t1 (6 live spans, 1 call, 30 tokens; its updated LLM span once, its
    # deleted retry not at all) and t4 (3 spans, 2 calls, 10).
    with_new = (2, 3.0, 5.0, 9.0, 45.0, 40.0, 1000.0, 50.0, 0.0)
    assert tuple(sides[1][key] for key in KEYS) == with_new
    # t2 (5 spans, its re-stored search once, 1 errored call, 20 tokens) and
    # t3 (1 span, 1 call, 10).
    with_old = (2, 2.0, 2.0, 6.0, 26.0, 30.0, 500.0, 30.0, 1.0)
    assert tuple(sides[0][key] for key in KEYS) == with_old
    assert mapped(sides[1]["tool_sum"]) == {"fetch": 1, "search": 2}
    assert mapped(sides[1]["tool_sq"]) == {"fetch": 1, "search": 4}
    assert mapped(sides[0]["tool_sum"]) == {"reminder": 1, "search": 1}


def test_an_empty_peer_list_still_binds(ch):
    rows = run(ch, why_behaviour.measures_query(PROJECT, *WINDOW, prompt([])))
    assert [(row["had"], row["traces"]) for row in rows] == [(1, 2)]


def test_a_model_is_compared_with_any_other_model(ch):
    model = {"kind": "model", "value": "openai/gpt-5"}
    rows = run(ch, why_behaviour.measures_query(PROJECT, *WINDOW, model))
    # t1 and t4 ran it; t2, t3 and t5 ran other models.
    assert {row["had"]: row["traces"] for row in rows} == {1: 2, 0: 3}


@pytest.mark.parametrize(("other", "with_it"), [("openai", 2), ("azure", 1)])
def test_a_model_without_its_provider_is_its_only_providers(ch, other, with_it):
    project = uuid.uuid4()
    ch.execute(
        "INSERT INTO spans (project_id, observation_type, start_time, trace_id, id,"
        " model, provider) VALUES",
        [
            (project, "llm", H0, trace, trace, "gpt-5", provider)
            for trace, provider in (("a", "openai"), ("b", ""), ("c", other))
            if (trace, provider) != ("c", "openai")
        ],
    )
    model = {"kind": "model", "value": "openai/gpt-5"}
    rows = run(ch, why_behaviour.measures_query(project, *WINDOW, model))
    assert {row["had"]: row["traces"] for row in rows}[1] == with_it


def test_each_path_step_carries_its_median_time(ch):
    query = why_behaviour.path_query(TIMED, *WINDOW, prompt([OLD]), [DAY])
    rows = {row["had"]: (row["path"], list(row["step_ms"])) for row in run(ch, query)}
    # The new version's three runs: the middle of 1000, 2000 and 3000 ms and
    # of 100, 300 and 200. The old one's two runs: the upper of each two.
    assert rows == {
        1: (["think", "search"], [2000, 200]),
        0: (["think", "search"], [700, 70]),
    }


def test_each_sides_path_is_its_root_spans_children_and_tool_calls_in_order(ch):
    query = why_behaviour.path_query(PROJECT, *WINDOW, prompt([OLD]), [DAY])
    rows = {row["had"]: (row["path"], row["traces"]) for row in run(ch, query)}
    # t1 and t4 have one run each; the tie goes to the first path in order.
    # t1's fetch, a tool its LLM call ran, is a step of its path too, as the
    # design's path shows each tool call. t3's root has no child, so the old
    # version's path is t2's.
    assert rows == {
        1: (["search", "think", "fetch", "search", "reply"], 1),
        0: (["search", "think", "reminder", "reply"], 1),
    }
    other_day = why_behaviour.path_query(PROJECT, *WINDOW, prompt([OLD]), [DAY_BEFORE])
    assert run(ch, other_day) == []
    assert all(row["truncated"] == 0 for row in run(ch, query))


def test_a_path_past_the_step_cap_is_cut_and_marked_truncated(ch):
    query = why_behaviour.path_query(THIRD, *WINDOW, prompt([OLD]), [DAY])
    rows = [
        (row["had"], row["path"], row["truncated"], row["traces"])
        for row in run(ch, query)
    ]
    # The runs of nine and ten steps share their first eight and group as one
    # truncated path; the run of exactly those eight is not pooled with them.
    first = ["think", *(f"s{step}" for step in range(2, 9))]
    assert len(first) == why_behaviour.MAX_STEPS
    assert rows == [(0, first, 1, 2)]


def test_the_result_row_cap_holds_only_the_rows_returned(ch):
    # Five traces in the window, two rows returned: a cap of three would
    # throw if it held the per-trace rows too.
    for query in (
        why_behaviour.measures_query(PROJECT, *WINDOW, prompt([OLD])),
        why_behaviour.path_query(PROJECT, *WINDOW, prompt([OLD]), [DAY]),
    ):
        sql, params = query
        assert len(run(ch, (sql, {**params, "result_rows": 3}))) == 2


def test_runs_pair_only_within_one_day_and_cell(ch):
    query = why_behaviour.pairs_query(PROJECT, *WINDOW, prompt([OLD]), [DAY])
    rows = [
        (row["a_trace"], row["a_failed"], row["b_trace"], row["b_failed"])
        for row in run(ch, query)
    ]
    # t1 (new) and t2 (old) share a root named agent and a first tool search;
    # t2's LLM span errored. t3's root is its LLM span and t4 called no tool,
    # so neither has a match.
    assert rows == [("t2", 1, "t1", 0)]
    other_day = why_behaviour.pairs_query(PROJECT, *WINDOW, prompt([OLD]), [DAY_BEFORE])
    assert run(ch, other_day) == []


def hashes(client, traces):
    """Each trace id's cityHash64, as ClickHouse computes it."""
    rows = client.execute(
        "SELECT trace, cityHash64(trace) FROM (SELECT arrayJoin(%(traces)s) AS trace)",
        {"traces": list(traces)},
    )
    return dict(rows)


def test_runs_pair_by_trace_hash_within_one_service_and_day(ch):
    olds = [f"old-{n}" for n in range(3)]
    news = [f"new-{n}" for n in range(3)]
    hashed = hashes(ch, [*olds, *news])

    def ranked(traces):
        return sorted(traces, key=lambda trace: (hashed[trace], trace))

    # The runs of the same hash rank on the two sides pair, in the order of
    # the hash of the run with the change; a run of another service or day
    # pairs with none.
    expected = sorted(
        zip(ranked(olds), ranked(news), strict=True),
        key=lambda pair: (hashed[pair[1]], pair[1]),
    )
    for project in (CELLS, CELLS_REVERSED):
        query = why_behaviour.pairs_query(
            project, *CELLS_WINDOW, prompt([OLD]), [DAY, DAY_BEFORE]
        )
        rows = [(row["a_trace"], row["b_trace"]) for row in run(ch, query)]
        assert rows == expected, project


def test_an_eval_pairs_runs_it_scored_and_flips_on_its_newest_score(ch, settings):
    settings.CH25_EVAL_LOGGER_TABLE = "tracer_eval_logger"
    # Run 3's score is stored twice, the first copy a fail.
    (stored,) = ch.execute(
        "SELECT count() FROM tracer_eval_logger WHERE id = %(id)s",
        {"id": uuid.UUID(int=0x403)},
    )
    assert stored == (2,)
    as_of = H0 + timedelta(minutes=LATE + 60)
    query = why_behaviour.pairs_query(
        SCORED, *WINDOW, prompt([OLD]), [DAY], JUDGE, as_of=as_of
    )
    rows = run(ch, query)
    # Run 5 was never scored by the judge, so runs 3 and 4 pair with runs 1
    # and 2. Run 2 was scored long after the window and keeps its pass; run 3
    # passed on its re-score and run 4 on its newer log row, so none failed.
    assert {row["b_trace"] for row in rows} == {str(trace_of(3)), str(trace_of(4))}
    assert {row["a_trace"] for row in rows} == {str(trace_of(1)), str(trace_of(2))}
    failed = {row["b_trace"]: row["b_failed"] for row in rows}
    assert failed == {str(trace_of(3)): 0, str(trace_of(4)): 0}
    assert all(row["a_failed"] == 0 for row in rows)
    # Read as of before run 2's score, run 2 is unscored and unpaired.
    query = why_behaviour.pairs_query(
        SCORED, *WINDOW, prompt([OLD]), [DAY], JUDGE, as_of=H0 + timedelta(days=2)
    )
    assert [row["a_trace"] for row in run(ch, query)] == [str(trace_of(1))]
    # By errors, every run counts and none failed.
    query = why_behaviour.pairs_query(SCORED, *WINDOW, prompt([OLD]), [DAY])
    rows = run(ch, query)
    assert len(rows) == 2
    assert all(row["a_failed"] == row["b_failed"] == 0 for row in rows)


def test_a_transcript_reads_the_live_llm_and_tool_spans_in_order(ch):
    query = why_behaviour.transcript_query(PROJECT, *WINDOW, ["t1", "t2", "t8"])
    rows = run(ch, query)
    kinds = {}
    for row in rows:
        kinds.setdefault(row["trace_id"], []).append(row["observation_type"])
    # t1's updated LLM span once, at its newest start; its deleted tool spans
    # and its chain span not at all.
    assert kinds == {
        "t1": ["tool", "llm", "tool", "tool"],
        "t2": ["tool", "llm", "tool"],
        "t8": ["tool"],
    }
    (wordy,) = [row for row in rows if row["trace_id"] == "t8"]
    assert wordy["output_text"] == LONG_REPLY[: why_behaviour.MAX_TEXT_CHARS]
    sql, params = query
    capped = run(ch, (sql, {**params, "spans": 2}))
    assert len([row for row in capped if row["trace_id"] == "t1"]) == 2


def test_the_units_still_spanned_are_read_by_id_alone(ch):
    # This project's traces in the window: not another project's, not one
    # from days before, and an id that names nothing matches nothing.
    asked = ["t1", "t2", "t6", "t7", "not-a-trace"]
    query = why_behaviour.units_present_query(PROJECT, *WINDOW, asked, sessions=False)
    assert {row["unit"] for row in run(ch, query)} == {"t1", "t2"}
    # Sessions by the id their spans record; one whose only span is stored
    # deleted is gone, and an id that is not a UUID fails nothing.
    asked = [str(SESSION_KEPT), str(SESSION_GONE), "not-a-session"]
    query = why_behaviour.units_present_query(PRESENT, *WINDOW, asked, sessions=True)
    assert [row["unit"] for row in run(ch, query)] == [str(SESSION_KEPT)]


def test_a_copy_moved_past_a_partial_hour_edge_still_replaces_the_one_before(ch):
    # Both copies of t9's and t10's spans are stored, the live one before the
    # window's edge and the deleted one after it.
    (stored,) = ch.execute(
        "SELECT count() FROM spans WHERE trace_id IN ('t9', 't10')",
    )
    assert stored == (4,)
    # The transcript read finds the deleted copy, not the live one before it.
    assert run(ch, why_behaviour.transcript_query(PROJECT, *EDGE, ["t9"])) == []
    # So do the reads that count and pair runs: t10 is not a run of the new
    # version, which leaves t1 and t4.
    rows = run(ch, why_behaviour.measures_query(PROJECT, *EDGE, prompt([OLD])))
    assert {row["had"]: row["traces"] for row in rows}[1] == 2
    query = why_behaviour.pairs_query(PROJECT, *EDGE, prompt([OLD]), [DAY])
    assert "t10" not in {row["b_trace"] for row in run(ch, query)}


def test_a_summary_counts_flips_over_matched_runs_and_quotes_a_worse_pair(
    ch, monkeypatch
):
    # The trace ids are not the project's stored traces; deletion is checked
    # in the API tests.
    monkeypatch.setattr(pairs, "deleted_source_ids", lambda *args: (set(), set()))
    candidate = {**prompt([OLD]), "label": "Support 2"}
    result = behaviour.summarise(
        SimpleNamespace(id=MANY),
        *WINDOW,
        candidate,
        run=lambda sql, params: run(ch, (sql, params)),
    )
    assert result["traces"] == {"a": 22, "b": 22} and result["reason"] is None
    # Every old run passed and five new ones errored, so whichever runs pair,
    # five pairs went worse.
    assert result["flips"] == {
        "worse": 5,
        "better": 0,
        "same": 17,
        "matched_on": pairs.MATCHED_ON,
    }
    flips = result["flips"]
    assert flips["worse"] + flips["better"] + flips["same"] <= 22
    example = result["example_pair"]
    assert example["after"]["trace_id"] in ERRORED
    assert example["before"]["trace_id"].startswith("many-old-")
    assert example["after"]["label"] == "Support 2 · error"
    assert [turn["role"] for turn in example["after"]["turns"]] == [
        "user",
        "tool",
        "assistant",
    ]
    replies = [example[side]["turns"][2] for side in ("before", "after")]
    assert [turn["text"] for turn in replies] == [
        "Your refund was sent.",
        "Sorry, that failed.",
    ]
    assert all(turn["differs"] for turn in replies)
    # Every span was stored when it was inserted, so the pair's arrival is known.
    assert example[pairs.ARRIVED] is not None


@pytest.mark.django_db
def test_a_span_updated_after_the_cutoff_keeps_its_first_arrival_and_is_retired(
    ch, observe_project, monkeypatch
):
    """A pair keeps when the first stored copy of a span of its runs arrived,
    however late the span was updated: r2's LLM span arrived before the
    cutoff and was updated after it, so the explanation saved with the pair
    is retired by the cutoff sweep, though every copy the transcript reads
    arrived after the cutoff. One that kept the earliest of those copies
    stays."""
    from tracer.models.why import WhyExplanation
    from tracer.services import analysis_retention
    from tracer.tests.test_analysis_retention import explanation

    def read(sql, params):
        return run(ch, (sql, params))

    # Both copies of r2's LLM span are stored, the older before the cutoff
    # and the newer after it; the transcript reads the newer.
    copies = ch.execute(
        "SELECT created_at FROM spans WHERE id = 'r2-1' ORDER BY _version"
    )
    older, newer = (utc(created_at) for (created_at,) in copies)
    assert (older, newer) == (utc(FIRST_ARRIVAL), utc(UPDATED_ARRIVAL))
    assert older < utc(CUTOFF) < newer
    query = why_behaviour.transcript_query(ARRIVALS, *WINDOW, ["r1", "r2"])
    assert [row["output_text"] for row in read(*query)] == [
        "Your refund was sent.",
        "Sorry, that failed again.",
    ]
    # The arrival read takes every copy, so r2's is its first copy's; a trace
    # with no span has no row.
    query = why_behaviour.arrival_query(ARRIVALS, *WINDOW, ["r0", "r1", "r2"])
    assert {row["trace_id"]: utc(row["arrived"]) for row in read(*query)} == {
        "r1": utc(LATE_ARRIVAL),
        "r2": older,
    }
    # The trace ids are not the project's stored traces; deletion is checked
    # in the API tests.
    monkeypatch.setattr(pairs, "deleted_source_ids", lambda *args: (set(), set()))
    pair = {"day": utc(H0).replace(hour=0), "a_trace": "r1", "b_trace": "r2"}
    labels = ("Other versions", "Support 2")
    example = pairs._example(ARRIVALS, *WINDOW, pair, labels, pairs.ERROR_WORDS, read)
    assert example["after"]["turns"][-1]["text"] == "Sorry, that failed again."
    assert example[pairs.ARRIVED] == older

    # The sweep at the cutoff measures the pair from the older copy and
    # retires it. Had the pair kept the earliest copy the transcript read,
    # r1's, it would stay.
    traces = ("r1", "r2")
    saved = explanation(observe_project, traces, arrived=example[pairs.ARRIVED])
    copies_read = explanation(observe_project, traces, arrived=utc(LATE_ARRIVAL))
    # The sweep retires explanations only while plan windows are enforced.
    monkeypatch.setattr(analysis_retention, "_plan_windows_enforced", lambda: True)
    result = analysis_retention.expire_analysis_data(
        organization_id=observe_project.organization_id, cutoff=utc(CUTOFF)
    )
    assert result["why_explanations"] == 1
    assert WhyExplanation._base_manager.get(pk=saved.pk).deleted
    assert not WhyExplanation._base_manager.get(pk=copies_read.pk).deleted
