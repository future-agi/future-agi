"""The behaviour statements run on a real ClickHouse: each trace's versions come
from its LLM spans, not its root; a trace that ran both versions is on the
candidate's side; its tool calls, spans, errors, LLM calls and output tokens
add up per side; another project's spans, spans outside the window and
soft-deleted spans stay out; a span stored twice counts once, by its newest
copy, and a span deleted after it was stored live stays out; each side's path
is its root span's direct children in start order, cut past the step cap and
marked truncated; and the result row cap holds the rows a statement returns,
not its per-trace rows."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2.query_builders import why_behaviour

pytestmark = pytest.mark.integration

PROJECT = uuid.UUID("00000000-0000-4000-8000-000000000201")
OTHER = uuid.UUID("00000000-0000-4000-8000-000000000202")
THIRD = uuid.UUID("00000000-0000-4000-8000-000000000203")
H0 = datetime(2026, 11, 30, 10)
OLD = uuid.UUID("00000000-0000-4000-8000-000000000211")
NEW = uuid.UUID("00000000-0000-4000-8000-000000000212")
UNRELATED = uuid.UUID("00000000-0000-4000-8000-000000000213")
WINDOW = (H0 - timedelta(hours=1), H0 + timedelta(hours=2))
DAY = "2026-11-30"
DAY_BEFORE = "2026-11-29"

# The columns these statements read.
SPANS_DDL = """
CREATE TABLE spans (
    project_id UUID,
    observation_type String,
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
    is_deleted UInt8 DEFAULT 0,
    _version UInt64 DEFAULT 1
) ENGINE = ReplacingMergeTree(_version, is_deleted)
ORDER BY (project_id, start_time, id)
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
]
# Later copies of three spans, in their own insert and each with a moved start
# so no merge folds them into the first copy: t1's LLM span updated, t2's
# search with a corrected start, and a tombstone over t1's live retry. Read
# by their newest copy, none changes a sum or a path.
COPIES = [
    (*llm("t1", "a2", NEW, "gpt-5", 30, minute=2.5, parent="a"), 2),
    (*span("t2", "b1", "tool", "search", minute=1.5, parent="b"), 2),
    (*span("t1", "a6", "tool", "retry", minute=7.5, parent="a", deleted=1), 2),
]
COLUMNS = (
    "project_id, observation_type, start_time, trace_id, id, parent_span_id,"
    " name, prompt_version_id, status, model, provider, completion_tokens,"
    " is_deleted"
)


@pytest.fixture(scope="module")
def ch():
    with _ch_test_owned_database("test_why_behaviour_") as database:
        with _ch_test_native_client(database=database) as client:
            client.execute(SPANS_DDL)
            client.execute(f"INSERT INTO spans ({COLUMNS}) VALUES", SPANS)
            client.execute(f"INSERT INTO spans ({COLUMNS}, _version) VALUES", COPIES)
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


def test_each_sides_path_is_its_root_spans_children_in_start_order(ch):
    query = why_behaviour.path_query(PROJECT, *WINDOW, prompt([OLD]), [DAY])
    rows = {row["had"]: (row["path"], row["traces"]) for row in run(ch, query)}
    # t1 and t4 have one run each; the tie goes to the first path in order.
    # t3's root has no child, so the old version's path is t2's.
    assert rows == {
        1: (["search", "think", "search", "reply"], 1),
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
