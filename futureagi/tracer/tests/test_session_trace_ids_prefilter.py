"""``session_trace_ids`` narrows its FINAL read without changing the answer.

The shipped read filtered spans by the remap-resolved session id, which no
index can serve, so every lookup scanned all of the project's spans. The read
now first finds the traces holding a span with any raw id that can resolve to
the session. These tests manufacture straddlers, a consolidation group, a
foreign project, a span that moved session in a later version and a deleted
span, and check the new read against the expected trace sets and against a
frozen copy of the shipped statement.

Runs against the configured ClickHouse (``CH25_*``); data lives under a fresh
project id and is deleted afterwards.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

START = datetime(2025, 1, 1, tzinfo=UTC)


def _client():
    from tracer.services.clickhouse.v2 import get_v2_config

    cfg = get_v2_config()
    try:
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=cfg["host"],
            port=cfg["http_port"],
            username=cfg["user"],
            password=cfg["password"] or "",
            database=cfg["database"],
            send_receive_timeout=15,
        )
        client.query("SELECT 1")
    except Exception:
        pytest.skip("ClickHouse not reachable for the session_trace_ids test")
    return client


def _ids(n):
    return [str(uuid.uuid4()) for _ in range(n)]


def _span(client, project_id, session_id, trace_id, span_id=None, **extra):
    """One span version; each call is its own insert, so its own part."""
    cols = {
        "project_id": project_id,
        "observation_type": "agent",
        "start_time": START,
        "trace_id": trace_id,
        "id": span_id or str(uuid.uuid4()),
        "name": "prefilter-span",
        "trace_session_id": session_id,
        "_version": 1,
        "is_deleted": 0,
        **extra,
    }
    client.command(
        f"INSERT INTO spans ({', '.join(cols)}) "
        f"VALUES ({', '.join(f'%({c})s' for c in cols)})",
        parameters=cols,
    )


def _remap(client, old_id, new_id):
    client.command(
        "INSERT INTO trace_session_id_remap (old_id, new_id, version) "
        "VALUES (%(o)s, %(n)s, %(v)s)",
        parameters={"o": old_id, "n": new_id, "v": START},
    )


def _shipped(reader, project_id, session_id):
    """The statement before the narrowing, kept here as the reference."""
    resolved = reader._resolve_session_ids_to_canonical([session_id])[session_id]
    join, pred = reader._session_filter_remap()
    rows = reader._client.query(
        f"SELECT DISTINCT toString(spans.trace_id) FROM spans FINAL {join} "
        f"WHERE spans.project_id = %(p)s AND {pred}",
        parameters={"p": project_id, "sid": resolved},
    ).result_rows
    return {str(r[0]) for r in rows}


@pytest.fixture()
def world():
    client = _client()
    project, other = _ids(2)
    plain, moved_to = _ids(2)
    strad_old, strad_new = _ids(2)
    group_a, group_b, group_new = _ids(3)
    t = dict(
        zip(
            [
                "plain",
                "plain2",
                "old",
                "new",
                "a",
                "b",
                "g",
                "other",
                "moved",
                "gone",
                "null",
                "nulled",
            ],
            _ids(12),
            strict=True,
        )
    )
    remaps = [(strad_old, strad_new), (group_a, group_new), (group_b, group_new)]
    try:
        _span(
            client,
            project,
            plain,
            t["plain"],
            observation_type="tool",
            total_tokens=7,
        )
        _span(client, project, plain, t["plain2"], total_tokens=5)
        _span(client, project, moved_to, t["plain2"])
        _span(client, project, strad_old, t["old"])
        _span(
            client,
            project,
            strad_new,
            t["new"],
            observation_type="tool",
            end_time=START + timedelta(seconds=2),
            total_tokens=17,
        )
        _span(client, other, strad_new, t["other"], observation_type="tool")
        _span(client, project, group_a, t["a"])
        _span(client, project, group_b, t["b"])
        _span(client, project, group_new, t["g"])
        for old_id, new_id in remaps:
            _remap(client, old_id, new_id)
        # Both projects have spans with the same session id.
        _span(client, other, plain, t["other"], total_tokens=31)
        # A span that moved to another session in its latest version, written
        # as a separate part so its older version sits in other granules.
        moved = str(uuid.uuid4())
        _span(client, project, plain, t["moved"], span_id=moved)
        _span(client, project, moved_to, t["moved"], span_id=moved, _version=2)
        # A span deleted in its latest version.
        gone = str(uuid.uuid4())
        _span(client, project, plain, t["gone"], span_id=gone)
        _span(client, project, plain, t["gone"], span_id=gone, _version=2, is_deleted=1)
        _span(client, project, None, t["null"])
        nulled = str(uuid.uuid4())
        _span(client, project, plain, t["nulled"], span_id=nulled)
        _span(client, project, None, t["nulled"], span_id=nulled, _version=2)
        yield {
            "project": project,
            "other": other,
            "plain": plain,
            "moved_to": moved_to,
            "strad": (strad_old, strad_new),
            "group": (group_a, group_b, group_new),
            "t": t,
        }
    finally:
        client.command(
            "ALTER TABLE spans DELETE WHERE project_id IN (%(p)s, %(o)s) "
            "SETTINGS mutations_sync=2",
            parameters={"p": project, "o": other},
        )
        client.command(
            "ALTER TABLE trace_session_id_remap DELETE WHERE old_id IN %(ids)s "
            "SETTINGS mutations_sync=2",
            parameters={"ids": tuple(old for old, _ in remaps)},
        )


def test_session_trace_ids_never_builds_the_global_survivor_map():
    from types import SimpleNamespace

    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    old, new, trace, project = _ids(4)
    seen = []

    class Client:
        def query(self, sql, parameters=None, settings=None):
            seen.append((sql, parameters))
            if "FROM spans FINAL" in sql:
                return SimpleNamespace(result_rows=[(old, trace)])
            return SimpleNamespace(result_rows=[(old, old), (new, old)])

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = Client()
    assert reader.session_trace_ids(project, new) == [trace]
    assert all("OVER (PARTITION BY" not in sql for sql, _ in seen)
    assert len(seen) == 2
    assert "old_id IN %(ids)s OR new_id IN %(ids)s" in seen[0][0]
    assert seen[0][1]["ids"] == (new,)
    sql, params = seen[-1]
    assert "trace_session_id_remap" not in sql
    assert set(params["aliases"]) == {old, new}
    assert "FROM spans FINAL" in sql
    assert "SELECT trace_id FROM spans" in sql


def test_membership_statements_bound_expanded_aliases():
    from unittest.mock import Mock

    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    # A consolidation group alone exceeds one span-query batch. The remaining
    # unrelated requests must still fit alongside both remap parameter arrays.
    aliases = _ids(1200)
    plain = _ids(2000)
    project, trace = _ids(2)
    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = Mock()
    reader._client.query.return_value.result_rows = [(aliases[0], trace)]
    reader.remap_groups = Mock(return_value=dict.fromkeys(aliases, aliases[0]))
    got = reader.session_trace_ids_map(project, [*plain, aliases[0]])
    assert got[aliases[0]] == [trace]
    seen = []
    for call in reader._client.query.call_args_list:
        params = call.kwargs["parameters"]
        assert len(params["aliases"]) <= 1000
        seen.extend(params["aliases"])
    assert sorted(seen) == sorted([*aliases, *plain])


def _recording_reader(groups, rows=()):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from tracer.services.clickhouse.v2.span_reader import CHSpanReader

    reader = CHSpanReader.__new__(CHSpanReader)
    reader._client = Mock()
    reader._client.query.return_value = SimpleNamespace(result_rows=list(rows))
    reader.remap_groups = Mock(return_value=groups)
    return reader


def _assert_reads_only_session_rows(call):
    sql = call.args[0]
    key = (
        "(project_id, observation_type, service_name, "
        "toStartOfHour(start_time), trace_id, id)"
    )
    # FINAL is narrowed to the rows that ever named the session, by their whole
    # sorting key; the remap table is not read inside the statement.
    assert f"{key} IN (SELECT {key[1:-1]} FROM spans WHERE" in sql
    assert "project_id = %(pid)s AND trace_session_id IN %(aliases)s)" in sql
    assert "trace_session_id_remap" not in sql
    # Membership may change between versions: it is judged after the merge.
    assert call.kwargs["settings"]["use_skip_indexes_if_final"] == 0
    assert call.kwargs["settings"]["optimize_move_to_prewhere_if_final"] == 0


def test_session_metrics_read_only_the_sessions_rows():
    old, new, project = _ids(3)
    groups = {old: old, new: old}

    reader = _recording_reader(groups, [(old, 3, 2, 17, 0.5, START, START)])
    metrics = reader.aggregate_by_session_ids([new], project_id=project)
    assert metrics[new]["span_count"] == 3
    assert metrics[new]["traces_count"] == 2
    [call] = reader._client.query.call_args_list
    _assert_reads_only_session_rows(call)
    assert set(call.kwargs["parameters"]["aliases"]) == {old, new}

    reader = _recording_reader(groups, [(4,)])
    count = reader.count_with_filters(
        project_id=project, session_id=new, observation_type="tool"
    )
    assert count == 4
    [call] = reader._client.query.call_args_list
    _assert_reads_only_session_rows(call)
    assert set(call.kwargs["parameters"]["aliases"]) == {old, new}


def test_session_metrics_never_split_a_session_between_batches(monkeypatch):
    import tracer.services.clickhouse.v2.span_reader as span_reader

    monkeypatch.setattr(span_reader, "_SESSION_TRACE_IDS_BATCH_SIZE", 3)
    first, first_new, second, second_new, plain, project = _ids(6)
    groups = {first: first, first_new: first, second: second, second_new: second}

    reader = _recording_reader(groups)
    assert (
        reader.aggregate_by_session_ids([first, second, plain], project_id=project)
        == {}
    )
    batches = [
        set(call.kwargs["parameters"]["aliases"])
        for call in reader._client.query.call_args_list
    ]
    # Two ids fill most of a batch, and a session's distinct traces can only be
    # counted in one statement.
    assert batches == [{first, first_new}, {second, second_new, plain}]


@pytest.mark.integration
def test_session_metrics_judge_membership_on_the_latest_version(world):
    from tracer.services.clickhouse.v2 import get_reader

    asked = [world["plain"], world["moved_to"], *world["group"]]
    with get_reader() as reader:
        metrics = reader.aggregate_by_session_ids(asked, project_id=world["project"])
        counts = {
            session_id: reader.count_with_filters(
                project_id=world["project"], session_id=session_id
            )
            for session_id in asked
        }
    # Spans that later moved away, lost their session or were deleted are not in
    # "plain"; the moved one is in its new session.
    for session_id in (world["plain"], world["moved_to"]):
        assert metrics[session_id]["traces_count"] == 2
        assert counts[session_id] == 2
    # Any id of a consolidated session reads all of it.
    for session_id in world["group"]:
        assert metrics[session_id]["traces_count"] == 3
        assert counts[session_id] == 3


@pytest.mark.integration
def test_shared_session_id_has_project_specific_metrics(world):
    from tracer.services.clickhouse.v2 import get_reader

    session_id = world["plain"]
    with get_reader() as reader:
        for project, tokens, traces, tools in (
            (world["project"], 12, 2, 1),
            (world["other"], 31, 1, 0),
        ):
            metrics = reader.aggregate_by_session_ids([session_id], project_id=project)
            assert metrics[session_id]["tokens"] == tokens
            assert metrics[session_id]["traces_count"] == traces
            tool_count = reader.count_with_filters(
                project_id=project,
                session_id=session_id,
                observation_type="tool",
            )
            assert tool_count == tools


@pytest.mark.integration
def test_remapped_session_baseline_uses_one_project(world):
    from simulate.utils.session_comparison import fetch_base_session_metrics

    _, raw_id = world["strad"]
    metrics = fetch_base_session_metrics(raw_id, project_id=world["project"])
    assert metrics == {
        "duration": 2,
        "tokens": 17,
        "turn_count": 2,
        "tools_count": 1,
    }


@pytest.mark.integration
def test_large_root_start_time_lookup_merges_bounded_reads(world):
    from unittest.mock import patch

    from tracer.services.clickhouse.v2 import get_reader
    from tracer.services.clickhouse.v2.span_reader import _FEED_TRACE_BATCH_SIZE

    t = world["t"]
    # Enough UUID literals to exceed ClickHouse's default max_query_size if
    # sent together. Put a live root at either end, and a foreign root inside.
    ids = [t["plain"], t["other"], *_ids(7000), t["b"]]
    with get_reader() as reader:
        expected = dict.fromkeys(ids)
        roots = reader.per_trace_root_span_start_times(
            [ids[0], ids[-1]], [world["project"]]
        )
        assert all(
            st is not None and st.replace(tzinfo=UTC) == START for st in roots.values()
        )
        expected.update(roots)
        with patch.object(reader._client, "query", wraps=reader._client.query) as query:
            result = reader.per_trace_root_span_start_times(ids, [world["project"]])
        assert result == expected
        assert all(
            len(call.kwargs["parameters"]["tids"]) <= _FEED_TRACE_BATCH_SIZE
            for call in query.call_args_list
        )


@pytest.mark.integration
def test_one_read_of_many_member_traces_matches_the_batches():
    """Past ``_FEED_TRACE_SINGLE_READ_MIN`` ids the Feed's user and session reads
    send one statement without FINAL. Its answer is the batches' answer: a span's
    newest version decides its user, its session and whether it exists."""
    from unittest.mock import patch

    import tracer.services.clickhouse.v2.span_reader as span_reader
    from tracer.services.clickhouse.v2 import get_reader

    client = _client()
    project, other = _ids(2)
    user, later_user, session, later_session = _ids(4)
    kept, changed, cleared, gone, foreign = _ids(5)
    try:
        _span(client, project, session, kept, end_user_id=user)
        for trace, newest in (
            (changed, {"end_user_id": later_user}),
            (cleared, {"end_user_id": None}),
            (gone, {"end_user_id": user, "is_deleted": 1}),
        ):
            span_id = str(uuid.uuid4())
            _span(client, project, session, trace, span_id=span_id, end_user_id=user)
            _span(
                client,
                project,
                later_session,
                trace,
                span_id=span_id,
                _version=2,
                **newest,
            )
        # Another project's span is not read, even for an id that was asked for.
        _span(client, other, session, foreign, end_user_id=user)
        # As text the ids pass the server's default max_query_size.
        ids = [kept, changed, cleared, gone, foreign, *_ids(7000)]
        with get_reader() as reader:
            with patch.object(span_reader, "_FEED_TRACE_SINGLE_READ_MIN", len(ids)):
                batched = (
                    reader.distinct_end_users_by_trace_ids(ids, [project]),
                    reader.trace_session_ids_by_trace_ids(ids, [project]),
                )
            with patch.object(
                reader._client, "query", wraps=reader._client.query
            ) as query:
                users = reader.distinct_end_users_by_trace_ids(ids, [project])
                sessions = reader.trace_session_ids_by_trace_ids(ids, [project])
        assert query.call_count == 2
        assert (users, sessions) == batched
        assert {tid: found for tid, found in users.items() if found} == {
            kept: {user},
            changed: {later_user},
        }
        assert sessions == {
            kept: session,
            changed: later_session,
            cleared: later_session,
        }
    finally:
        client.command(
            "ALTER TABLE spans DELETE WHERE project_id IN (%(p)s, %(o)s) "
            "SETTINGS mutations_sync=2",
            parameters={"p": project, "o": other},
        )


@pytest.mark.integration
def test_split_consolidation_group_matches_unbatched_read(world):
    from unittest.mock import patch

    import tracer.services.clickhouse.v2.span_reader as span_reader
    from tracer.services.clickhouse.v2 import get_reader

    group_a, group_b, group_new = world["group"]
    session_ids = [group_a, group_b, group_new]
    with get_reader() as reader:
        expected = reader.session_trace_ids_map(world["project"], session_ids)
        with patch.object(span_reader, "_SESSION_TRACE_IDS_BATCH_SIZE", 2):
            got = reader.session_trace_ids_map(world["project"], session_ids)
    assert {sid: set(tids) for sid, tids in got.items()} == {
        sid: set(tids) for sid, tids in expected.items()
    }


@pytest.mark.integration
def test_session_trace_ids_matches_the_shipped_read(world):
    from tracer.services.clickhouse.v2 import get_reader

    t = world["t"]
    strad_old, strad_new = world["strad"]
    group_a, group_b, group_new = world["group"]
    expected = {
        world["plain"]: {t["plain"], t["plain2"]},
        world["moved_to"]: {t["plain2"], t["moved"]},
        strad_old: {t["old"], t["new"]},
        strad_new: {t["old"], t["new"]},
        group_a: {t["a"], t["b"], t["g"]},
        group_b: {t["a"], t["b"], t["g"]},
        group_new: {t["a"], t["b"], t["g"]},
        str(uuid.uuid4()): set(),
    }
    from contextlib import nullcontext
    from unittest.mock import patch

    from tracer.queries import feed

    with get_reader() as reader:
        with (
            patch.object(feed, "get_reader", return_value=nullcontext(reader)),
            patch.object(reader._client, "query", wraps=reader._client.query) as query,
        ):
            got_map = feed._session_traces_map(list(expected), world["project"])
        assert query.call_count == 3  # Remap, live membership, and root times.
        assert {sid: set(tids) for sid, tids in got_map.items()} == {
            sid: tids for sid, tids in expected.items() if tids
        }
        for session_id, traces in expected.items():
            got = set(reader.session_trace_ids(world["project"], session_id))
            assert got == traces, session_id
            assert got == _shipped(reader, world["project"], session_id)


@pytest.mark.integration
def test_session_trace_ids_uses_latest_remap_membership():
    from tracer.services.clickhouse.v2 import get_reader

    client = _client()
    project, old_a, old_b, new_a, new_b = _ids(5)
    trace_a, trace_b, trace_na, trace_nb = _ids(4)
    try:
        _remap(client, old_a, new_a)
        _remap(client, old_b, new_a)
        client.command(
            "INSERT INTO trace_session_id_remap (old_id, new_id, version) "
            "VALUES (%(o)s, %(n)s, %(v)s)",
            parameters={"o": old_a, "n": new_b, "v": START + timedelta(seconds=1)},
        )
        for session, trace in (
            (old_a, trace_a),
            (old_b, trace_b),
            (new_a, trace_na),
            (new_b, trace_nb),
        ):
            _span(client, project, session, trace)
        with get_reader() as reader:
            for session in (old_a, new_b, old_b, new_a):
                expected = (
                    {trace_a, trace_nb}
                    if session in (old_a, new_b)
                    else {trace_b, trace_na}
                )
                assert set(reader.session_trace_ids(project, session)) == expected
                assert _shipped(reader, project, session) == expected
            assert set(reader.session_trace_ids(project, new_a.upper())) == {
                trace_b,
                trace_na,
            }
    finally:
        client.command(
            "ALTER TABLE spans DELETE WHERE project_id = %(p)s SETTINGS mutations_sync=2",
            parameters={"p": project},
        )
        client.command(
            "ALTER TABLE trace_session_id_remap DELETE WHERE old_id IN %(ids)s "
            "SETTINGS mutations_sync=2",
            parameters={"ids": (old_a, old_b)},
        )


@pytest.mark.integration
def test_evidence_pairing_uses_one_root_across_sessions_and_projects(world):
    from tracer.selectors.observe_evidence import session_survivors, traces_in_sessions
    from tracer.services.clickhouse.v2 import get_reader

    project, other = world["project"], world["other"]
    trace = world["t"]["plain2"]
    sessions = [world["plain"], world["moved_to"]]
    # Same start time, two different session ids. ClickHouse breaks ties by id.
    with get_reader() as reader:
        first = reader.trace_units([trace], project_id=project)[trace].session_id
        assert first in sessions
        for session in sessions:
            roots = reader.roots_by_session_ids(
                [session], project_id=project, first_per_trace=True
            )
            assert sum(str(root.trace_id) == trace for root in roots) == int(
                session == first
            )
    assert traces_in_sessions(project, [trace], sessions) == {(trace, first)}
    assert not traces_in_sessions(other, [trace], sessions)
    assert not traces_in_sessions(project, [world["t"]["gone"]], sessions)
    aliases = list(world["group"])
    owners, group = session_survivors([aliases[0], aliases[2], world["plain"]])
    assert owners[world["plain"]] == world["plain"]
    assert owners[aliases[0]] == owners[aliases[2]] == group[aliases[1]]
    assert traces_in_sessions(project, [world["t"]["a"]], aliases) == {
        (world["t"]["a"], alias) for alias in aliases
    }
