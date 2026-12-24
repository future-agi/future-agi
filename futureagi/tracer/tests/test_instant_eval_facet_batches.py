"""``read_facets`` reads more rows than one read takes in the order their
spans start, each read bounded to its rows' spans, and gives exactly what one
read of the whole window gives.

The world is a few thousand synthetic sessions: some straddle the window's
edges, some run over several days, some roots never end, some child spans
start before their root or minutes after it ends, and some spans are deleted.
The reference is the facet read as it was: every read covers the whole window
(a user's sessions: all of time).

Runs against the configured ClickHouse (``CH25_*``); data lives under a fresh
project id and is deleted afterwards. The facet readers also consult real PG
project-generation and source-deletion markers, so those tests enable django_db
rather than bypassing the liveness checks.
"""

from __future__ import annotations

import hashlib
import json
import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services import instant_eval_rows as rows
from tracer.services import instant_eval_users
from tracer.tests.test_session_trace_ids_prefilter import _client

W0 = datetime(2025, 3, 1, tzinfo=UTC)
# A short window keeps the world to a few parts: the table's projections make
# each part costly to write and to delete.
W1 = datetime(2025, 3, 4, tzinfo=UTC)
SESSIONS = 6000
COLUMNS = [
    "project_id",
    "observation_type",
    "start_time",
    "end_time",
    "trace_id",
    "id",
    "parent_span_id",
    "name",
    "trace_session_id",
    "end_user_id",
    "model",
    "status",
    "input",
    "attrs_string",
    "is_deleted",
]


def _session(rng, project, sid, user, start, gap, turns):
    """One session's spans, a turn every ``gap()`` seconds from ``start``."""
    out, t = [], start
    for _ in range(turns):
        trace, root = str(uuid.uuid4()), str(uuid.uuid4())
        took = timedelta(seconds=rng.uniform(1, 90))
        end = None if rng.random() < 0.03 else t + took
        out.append(
            [project, "agent", t, end, trace, root, "", "turn", sid, user, "", "OK"]
            + [json.dumps([{"role": "user", "content": f"turn {t:%H%M%S}"}]), {}, 0]
        )
        for _ in range(rng.randint(0, 3)):
            if rng.random() < 0.05:
                # A child that starts minutes after its root ends.
                c = t + took + timedelta(seconds=rng.uniform(60, 600))
            else:
                # Clock skew: a child can start a moment before its root.
                c = t + timedelta(seconds=rng.uniform(-2, took.total_seconds()))
            out.append(
                [project, "llm", c, c + timedelta(seconds=1), trace]
                + [str(uuid.uuid4()), root, "call", sid, None]
                + [rng.choice(["gpt-4.1", "gpt-4.1-mini"])]
                + ["ERROR" if rng.random() < 0.05 else "OK", "", {}]
                + [int(rng.random() < 0.02)]
            )
        t += timedelta(seconds=gap())
    return out


@pytest.fixture(scope="module")
def world():
    client = _client()
    rng = random.Random(8103)
    project = str(uuid.uuid4())
    users = [str(uuid.uuid4()) for _ in range(500)]
    sessions, spans, by_user, long = [], [], {}, []
    for n in range(SESSIONS):
        sid, user = str(uuid.uuid4()), rng.choice(users)
        if n % 50 == 0:
            # Three turns a day or more apart, inside the window.
            start = W0 + timedelta(hours=rng.uniform(0, 6))
            spans += _session(
                rng, project, sid, user, start, lambda: rng.uniform(26, 30) * 3600, 3
            )
            long.append(sid)
        else:
            # Minutes long, starting up to half a day either side of the window.
            start = W0 + timedelta(hours=rng.uniform(-12, 3 * 24 + 12))
            spans += _session(
                rng,
                project,
                sid,
                user,
                start,
                lambda: rng.uniform(5, 600),
                rng.randint(1, 5),
            )
        sessions.append(sid)
        by_user.setdefault(user, []).append(sid)
    for row in spans:
        row[0], row[8] = uuid.UUID(row[0]), uuid.UUID(row[8])
        row[9] = uuid.UUID(row[9]) if row[9] else None
    client.insert("spans", spans, column_names=COLUMNS)
    try:
        yield {
            "project": project,
            "sessions": sessions,
            "users": users,
            "long": long,
            "traces": sorted({r[4] for r in spans}),
            "spans": [r[5] for r in spans],
        }
    finally:
        client.command(
            "ALTER TABLE spans DELETE WHERE project_id = %(p)s "
            "SETTINGS mutations_sync=2",
            parameters={"p": project},
        )


def _md5(facets):
    lines = sorted(
        json.dumps([k, v], sort_keys=True, default=str) for k, v in facets.items()
    )
    return hashlib.md5("\n".join(lines).encode()).hexdigest()


def _whole_window(project, row_type, ids, start=W0, end=W1):
    """The read as it was: every read covers the whole window."""
    out = {}
    for chunk in rows._chunks(ids, 5000):
        out.update(rows.read_facets(project, row_type, chunk, start=start, end=end))
    return out


def _bounded(monkeypatch, batch):
    """Read ``batch`` rows at a time, recording each read's bounds."""
    monkeypatch.setattr(rows, "_FACET_BATCH", batch)
    reads, ch = [], rows._ch
    monkeypatch.setattr(
        rows,
        "_ch",
        lambda sql, params: reads.append(params) or ch(sql, params),
    )
    return reads


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("batch", [1000, 5000])
def test_sessions_read_a_slice_at_a_time_match_the_whole_window(
    world, monkeypatch, batch
):
    ids = [*world["sessions"], str(uuid.uuid4())]
    expected = _whole_window(world["project"], "sessions", ids)
    reads = _bounded(monkeypatch, batch)
    got = rows.read_facets(world["project"], "sessions", ids, start=W0, end=W1)
    assert len(got) == SESSIONS
    assert _md5(got) == _md5(expected)
    # Each read covers a slice of the window, not all of it.
    slices = [p["b_end"] - p["b_start"] for p in reads if "b_start" in p]
    window = W1 - W0 + timedelta(days=2)
    assert len(slices) == -(-SESSIONS // batch)
    assert all(width < window for width in slices)
    assert sum(slices, timedelta()) < len(slices) * window


@pytest.mark.integration
@pytest.mark.django_db
def test_a_session_longer_than_a_day_reads_every_turn(world, monkeypatch):
    expected = _whole_window(world["project"], "sessions", world["sessions"])
    _bounded(monkeypatch, 1000)
    got = rows.read_facets(
        world["project"], "sessions", world["sessions"], start=W0, end=W1
    )
    for sid in world["long"]:
        assert got[sid] == expected[sid]
    longest = max(world["long"], key=lambda s: got[s]["duration_ms"] or 0)
    assert got[longest]["duration_ms"] > 2 * 24 * 3600 * 1000
    assert got[longest]["turns"] == 3


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("row_type", ["traces", "spans"])
def test_traces_and_spans_read_a_slice_at_a_time_match(world, monkeypatch, row_type):
    ids = world[row_type][:6000]
    expected = _whole_window(world["project"], row_type, ids)
    _bounded(monkeypatch, 1000)
    got = rows.read_facets(world["project"], row_type, ids, start=W0, end=W1)
    assert got and _md5(got) == _md5(expected)


@pytest.mark.integration
@pytest.mark.django_db
def test_a_users_sessions_read_in_the_window_match_all_of_time(world, monkeypatch):
    """A user question's sessions were read over all of time; they are now
    read in the run's window and a day either side, a slice at a time."""
    sids = instant_eval_users.user_sessions(world["project"], world["users"], W0, W1)
    assert len(sids) > 1000
    expected = _whole_window(world["project"], "sessions", sids, None, None)
    _bounded(monkeypatch, 1000)
    got = rows.read_facets(world["project"], "sessions", sids, start=W0, end=W1)
    assert _md5(got) == _md5(expected)


@pytest.mark.integration
@pytest.mark.django_db
def test_the_pick_reads_each_rows_extent(world):
    """The pick hands over the same extents ``read_facets`` would read."""
    filters, start, end = rows._frozen_filters(
        [
            {
                "column_id": "created_at",
                "filter_config": {
                    "filter_type": "datetime",
                    "filter_op": "between",
                    "filter_value": [W0.isoformat(), W1.isoformat()],
                },
            }
        ],
        "sessions",
    )
    for unit in ("sessions", "traces"):
        plain = rows.pick_rows(world["project"], unit, filters, n=3000, after=None)
        extents = {}
        picked = rows.pick_rows(
            world["project"],
            unit,
            filters,
            n=3000,
            after=None,
            extents=extents,
            window=(start, end),
        )
        assert picked == plain and len(picked) == 3000
        ids = [rid for rid, _ in picked]
        assert extents == rows._row_extents(
            world["project"], rows.ROW_TYPE[unit], ids, start=start, end=end
        )


def test_every_users_label_is_found_however_many_users_a_read_has(monkeypatch):
    """The label lookup can't parse a statement for more than about 2,000
    users, and comes back empty; a read of 3,000 users still labels them all."""
    uids = [str(uuid.uuid4()) for _ in range(3000)]
    # This test isolates label batching, not the remote remap dictionary.
    monkeypatch.setattr(
        rows, "_resolve", lambda kind, ids: ({i: [i] for i in ids}, {i: i for i in ids})
    )
    monkeypatch.setattr(rows, "_user_survivors", lambda ids: {i: i for i in ids})
    monkeypatch.setattr(
        rows,
        "_ch",
        lambda sql, params: [
            {"rid": rid, "uid": uid, "t": W0, "turns": 1, "dur": 0, "err": 0}
            for rid, uid in zip(params["ids"], uids, strict=False)
        ],
    )

    def labels(ids):
        ids = list(ids)
        return {} if len(ids) > 2000 else {i: f"user {i}" for i in ids}

    monkeypatch.setattr(rows, "_user_labels", labels)
    got = rows.read_facets("p", "sessions", [str(uuid.uuid4()) for _ in uids])
    assert len(got) == 3000
    assert all(f["user_label"] == f"user {f['end_user_id']}" for f in got.values())


GONE = "[preview] Where is order #1?"


def _ref(text):
    """An items_v1 excerpt-source ref as the facet read selects it."""
    return (text, "p", "items_v1", "{}", "scope", [], [], W0)


@pytest.fixture
def unreadable_sources(monkeypatch):
    """Facet reads whose excerpt sources are refs: one whose content is gone
    (its text is the stored preview), the others rebuilt in full."""
    from tracer.services.clickhouse.v2 import query_service, trajectory_refs
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        CONTENT_HYDRATED,
        CONTENT_MISSING,
    )

    states = []

    def prefixes(values, *, state, **_):
        states.append(state)
        return [
            trajectory_refs.SideText(v[0], CONTENT_MISSING)
            if v[0] == GONE
            else trajectory_refs.SideText(f"full {v[0]}", CONTENT_HYDRATED)
            for v in values
        ]

    monkeypatch.setattr(trajectory_refs, "hydrate_ref_prefixes", prefixes)
    monkeypatch.setattr(query_service, "V2AnalyticsQueryService", lambda: None)
    monkeypatch.setattr(rows, "_user_survivors", lambda ids: {i: i for i in ids})
    monkeypatch.setattr(rows, "_user_labels", lambda ids: {})
    return states


def _facet_row(rid, raw, *, t, raw_at=None, traces=("t",)):
    return {
        "rid": rid,
        "t": t,
        "source_created_at": t,
        "uid": None,
        "turns": len(traces),
        "dur": 0,
        "err": 0,
        "m": "",
        "raw": raw,
        "tid": "",
        "kind": "",
        "name": "",
        "t_end": t,
        "traces": list(traces),
        "m_at": t,
        "raw_at": raw_at or t,
    }


@pytest.mark.parametrize("state", ["READY", "KILLED"])
def test_an_excerpt_whose_source_is_gone_is_empty_and_flagged(
    unreadable_sources, monkeypatch, state
):
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
        pinned_read_state,
    )

    monkeypatch.setattr(
        rows, "_resolve", lambda kind, ids: ({i: [i] for i in ids}, {i: i for i in ids})
    )
    monkeypatch.setattr(
        rows,
        "_ch",
        lambda sql, params: [
            _facet_row("gone", _ref(GONE), t=W0),
            _facet_row("read", _ref("where is it?"), t=W0),
            _facet_row("inline", "plain input", t=W0),
        ],
    )
    with pinned_read_state(TrajectoryReadState[state]):
        got = rows.read_facets("p", "traces", ["gone", "read", "inline"])
    assert (got["gone"]["excerpt"], got["gone"]["excerpt_unavailable"]) == ("", True)
    assert all("preview" not in str(v) for v in got["gone"].values())
    assert got["read"]["excerpt"] == "full where is it?"
    assert got["read"]["excerpt_unavailable"] is False
    assert (got["inline"]["excerpt"], got["inline"]["excerpt_unavailable"]) == (
        "plain input",
        False,
    )
    # Hydrated under the state the SQL was built with.
    assert unreadable_sources == [TrajectoryReadState[state]]


def test_the_excerpt_hydrates_under_the_state_the_facet_sql_was_built_with(
    unreadable_sources, monkeypatch
):
    """The read state is resolved once per read: a state that turns
    NOT_READY after the SQL selected refs is never asked, so no ref's
    preview passes for inline text."""
    from tracer.services.clickhouse.v2 import trajectory_hydration
    from tracer.services.clickhouse.v2.trajectory_hydration import TrajectoryReadState

    asked = []

    def read_state(source=None):
        asked.append(source)
        return (
            TrajectoryReadState.READY
            if len(asked) == 1
            else TrajectoryReadState.NOT_READY
        )

    monkeypatch.setattr(trajectory_hydration, "trajectory_read_state", read_state)
    monkeypatch.setattr(
        rows, "_resolve", lambda kind, ids: ({i: [i] for i in ids}, {i: i for i in ids})
    )
    monkeypatch.setattr(
        rows,
        "_ch",
        lambda sql, params: [
            _facet_row("gone", _ref(GONE), t=W0),
            _facet_row("read", _ref("where is it?"), t=W0),
        ],
    )
    got = rows.read_facets("p", "traces", ["gone", "read"])
    assert len(asked) == 1
    assert unreadable_sources == [TrajectoryReadState.READY]
    assert (got["gone"]["excerpt"], got["gone"]["excerpt_unavailable"]) == ("", True)
    assert got["read"]["excerpt"] == "full where is it?"


def test_a_spans_unreadable_excerpt_keeps_only_its_kind_and_name(
    unreadable_sources, monkeypatch
):
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
        pinned_read_state,
    )

    monkeypatch.setattr(
        rows, "_resolve", lambda kind, ids: ({i: [i] for i in ids}, {i: i for i in ids})
    )
    row = {**_facet_row("s1", _ref(GONE), t=W0), "kind": "LLM", "name": "call"}
    monkeypatch.setattr(rows, "_ch", lambda sql, params: [row])
    with pinned_read_state(TrajectoryReadState.READY):
        got = rows.read_facets("p", "spans", ["s1"])
    assert (got["s1"]["excerpt"], got["s1"]["excerpt_unavailable"]) == (
        "llm · call",
        True,
    )


@pytest.mark.parametrize("first_message_gone", [True, False])
def test_a_merged_sessions_excerpt_and_its_flag_come_from_the_same_part(
    unreadable_sources, monkeypatch, first_message_gone
):
    """A session read under two ids: its excerpt is the earliest root's,
    and so is whether it could be read, whichever part starts first."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
        pinned_read_state,
    )

    monkeypatch.setattr(
        rows,
        "_resolve",
        lambda kind, ids: (
            {"s-new": ["s-old", "s-new"]},
            {"s-old": "s-new", "s-new": "s-new"},
        ),
    )
    early, late = W0, W0 + timedelta(minutes=5)
    gone, read = _ref(GONE), _ref("hi")
    first, second = (gone, read) if first_message_gone else (read, gone)
    # The part that starts first holds the later root message.
    parts = [
        _facet_row("s-old", first, t=late, raw_at=early, traces=("a",)),
        _facet_row("s-new", second, t=early, raw_at=late, traces=("b",)),
    ]
    monkeypatch.setattr(rows, "_ch", lambda sql, params: [dict(p) for p in parts])
    with pinned_read_state(TrajectoryReadState.READY):
        got = rows.read_facets("p", "sessions", ["s-old", "s-new"])
    for asked in ("s-old", "s-new"):
        facets = got[asked]
        assert facets["turns"] == 2
        if first_message_gone:
            assert (facets["excerpt"], facets["excerpt_unavailable"]) == ("", True)
        else:
            assert (facets["excerpt"], facets["excerpt_unavailable"]) == (
                "full hi",
                False,
            )


@pytest.mark.parametrize("gone_part_starts_first", [True, False])
def test_a_merged_sessions_readable_root_wins_a_tie_with_a_gone_one(
    unreadable_sources, monkeypatch, gone_part_starts_first
):
    """A session read under two ids whose root messages share an instant:
    the readable one is its excerpt, not the one whose content is gone,
    whichever part starts first."""
    from tracer.services.clickhouse.v2.trajectory_hydration import (
        TrajectoryReadState,
        pinned_read_state,
    )

    monkeypatch.setattr(
        rows,
        "_resolve",
        lambda kind, ids: (
            {"s-new": ["s-old", "s-new"]},
            {"s-old": "s-new", "s-new": "s-new"},
        ),
    )
    early, late = W0, W0 + timedelta(minutes=5)
    first, second = _ref(GONE), _ref("hi")
    if not gone_part_starts_first:
        first, second = second, first
    parts = [
        _facet_row("s-old", first, t=early, raw_at=early, traces=("a",)),
        _facet_row("s-new", second, t=late, raw_at=early, traces=("b",)),
    ]
    monkeypatch.setattr(rows, "_ch", lambda sql, params: [dict(p) for p in parts])
    with pinned_read_state(TrajectoryReadState.READY):
        got = rows.read_facets("p", "sessions", ["s-old", "s-new"])
    for asked in ("s-old", "s-new"):
        facets = got[asked]
        assert facets["turns"] == 2
        assert (facets["excerpt"], facets["excerpt_unavailable"]) == (
            "full hi",
            False,
        )


# Past the excerpt cut in bytes, and byte 6000 is inside an "é".
LONG_NON_ASCII = "a" + "é" * 4000


def _insert_roots(project, inputs):
    """One root span per input, each its own trace and session, all starting
    at the same instant. Returns ``(session, trace, span)`` ids per input."""
    start = W0 + timedelta(hours=1)
    spans, ids = [], []
    for text in inputs:
        sid, trace, span = uuid.uuid4(), str(uuid.uuid4()), str(uuid.uuid4())
        spans.append(
            [uuid.UUID(project), "agent", start, start + timedelta(seconds=1)]
            + [trace, span, "", "turn", sid, None, "", "OK", text, {}, 0]
        )
        ids.append((str(sid), trace, span))
    _client().insert("spans", spans, column_names=COLUMNS)
    return ids


def _drop_project(project):
    _client().command(
        "ALTER TABLE spans DELETE WHERE project_id = %(p)s SETTINGS mutations_sync=2",
        parameters={"p": project},
    )


@pytest.mark.integration
@pytest.mark.django_db
@pytest.mark.parametrize("row_type", ["sessions", "traces", "spans"])
def test_a_long_non_ascii_input_is_cut_by_characters(row_type):
    """The excerpt source is cut by characters, so a cut never splits one and
    the read gives text rather than failing on raw bytes."""
    project = str(uuid.uuid4())
    try:
        (ids,) = _insert_roots(project, [LONG_NON_ASCII])
        rid = ids[("sessions", "traces", "spans").index(row_type)]
        got = rows.read_facets(project, row_type, [rid], start=W0, end=W1)
        excerpt = got[rid]["excerpt"]
        # A span's excerpt starts with its kind and name.
        assert isinstance(excerpt, str) and "aé" in excerpt
        assert "\ufffd" not in excerpt
    finally:
        _drop_project(project)


@pytest.mark.integration
@pytest.mark.django_db
def test_a_merged_session_compares_a_long_non_ascii_root_as_text(monkeypatch):
    """Two parts of one session whose roots start at the same instant: the
    tie on the excerpt source compares text, so the first one in order wins."""
    project = str(uuid.uuid4())
    try:
        (first, *_), (second, *_) = _insert_roots(project, [LONG_NON_ASCII, "b" * 7000])
        monkeypatch.setattr(
            rows,
            "_resolve",
            lambda kind, ids: (
                {second: [first, second]},
                {first: second, second: second},
            ),
        )
        got = rows.read_facets(project, "sessions", [first, second], start=W0, end=W1)
        for asked in (first, second):
            assert got[asked]["turns"] == 2
            assert got[asked]["excerpt"].startswith("aé")
    finally:
        _drop_project(project)
