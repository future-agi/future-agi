"""Unit tests for bounded ClickHouse IN-list chunking in Error Feed queries."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from tracer.queries import feed


def _reader_ctx(reader: MagicMock):
    @contextmanager
    def _cm():
        yield reader

    return _cm


def test_fetch_users_affected_batch_chunks_trace_ids_and_deduplicates_users() -> None:
    proj = uuid.uuid4()
    c1, c2 = uuid.uuid4(), uuid.uuid4()
    tids = [uuid.uuid4() for _ in range(5)]
    members = [
        (tids[0], None, c1, proj),
        (tids[1], None, c1, proj),
        (tids[2], None, c1, proj),
        (tids[2], None, c2, proj),
        (tids[3], None, c2, proj),
        (tids[4], None, c2, proj),
    ]
    user_map = {
        str(tids[0]): {"u1", "u2"},
        str(tids[1]): {"u2"},
        str(tids[2]): {"u3"},
        str(tids[3]): {"u3", "u4"},
        str(tids[4]): {"u5"},
    }
    seen_chunks: list[list[str]] = []
    reader = MagicMock()

    def _fake_users(chunk: list[str], project_ids: list[str] | None):
        seen_chunks.append(list(chunk))
        assert project_ids == [str(proj)]
        return {tid: user_map[tid] for tid in chunk if tid in user_map}

    reader.distinct_end_users_by_trace_ids.side_effect = _fake_users

    with (
        patch.object(feed, "_CH_TRACE_ID_CHUNK_SIZE", 2),
        patch.object(feed, "get_reader", _reader_ctx(reader)),
    ):
        counts = feed._fetch_users_affected_batch(members)

    assert len(seen_chunks) == 3
    assert all(len(c) <= 2 for c in seen_chunks)
    assert sorted(tid for c in seen_chunks for tid in c) == sorted(
        str(t) for t in tids
    )
    # c1 has u1, u2, u3; c2 has u3, u4, u5.
    assert counts == {str(c1): 3, str(c2): 3}


def test_fetch_sessions_batch_chunks_trace_ids_and_merges_with_junction_sessions() -> (
    None
):
    proj = uuid.uuid4()
    c1, c2 = uuid.uuid4(), uuid.uuid4()
    tids = [uuid.uuid4() for _ in range(5)]
    direct_sess = uuid.uuid4()
    members = [
        (tids[0], None, c1, proj),
        (tids[1], None, c1, proj),
        (tids[2], None, c1, proj),
        (None, direct_sess, c1, proj),
        (tids[3], None, c2, proj),
        (tids[4], None, c2, proj),
    ]
    sess_map = {
        str(tids[0]): str(direct_sess),
        str(tids[1]): "sess-2",
        str(tids[2]): "sess-2",
        str(tids[3]): "sess-3",
        str(tids[4]): "sess-4",
    }
    seen_chunks: list[list[str]] = []
    reader = MagicMock()

    def _fake_sessions(chunk: list[str], project_ids: list[str] | None):
        seen_chunks.append(list(chunk))
        assert project_ids == [str(proj)]
        return {tid: sess_map[tid] for tid in chunk if tid in sess_map}

    reader.trace_session_ids_by_trace_ids.side_effect = _fake_sessions

    with (
        patch.object(feed, "_CH_TRACE_ID_CHUNK_SIZE", 2),
        patch.object(feed, "get_reader", _reader_ctx(reader)),
    ):
        counts = feed._fetch_sessions_batch(members)

    assert len(seen_chunks) == 3
    assert all(len(c) <= 2 for c in seen_chunks)
    # c1 has direct_sess (shared with tids[0]) + sess-2; c2 has sess-3, sess-4.
    assert counts == {str(c1): 2, str(c2): 2}


def test_session_traces_map_chunks_session_and_trace_reads() -> None:
    base = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    sids = ["s1", "s2", "s3"]
    sid_map = {
        "s1": ["t1", "t2"],
        "s2": ["t3", "t4"],
        "s3": ["t5"],
    }
    starts = {
        "t1": base,
        "t2": base + timedelta(minutes=5),
        "t3": base + timedelta(minutes=2),
        "t4": base + timedelta(minutes=1),
        "t5": base + timedelta(minutes=3),
    }
    sid_chunks: list[list[str]] = []
    tid_chunks: list[list[str]] = []
    reader = MagicMock()

    def _fake_sid_map(project_id: str, chunk: list[str]):
        assert project_id == "proj-1"
        sid_chunks.append(list(chunk))
        return {sid: sid_map[sid] for sid in chunk}

    def _fake_starts(chunk: list[str], project_ids: list[str]):
        assert project_ids == ["proj-1"]
        tid_chunks.append(list(chunk))
        return {tid: starts[tid] for tid in chunk}

    reader.session_trace_ids_map.side_effect = _fake_sid_map
    reader.per_trace_root_span_start_times.side_effect = _fake_starts

    with (
        patch.object(feed, "_CH_TRACE_ID_CHUNK_SIZE", 2),
        patch.object(feed, "get_reader", _reader_ctx(reader)),
    ):
        resolved = feed._session_traces_map(sids, "proj-1")

    assert len(sid_chunks) == 2
    assert all(len(c) <= 2 for c in sid_chunks)
    assert len(tid_chunks) == 3
    assert all(len(c) <= 2 for c in tid_chunks)
    assert resolved == {
        "s1": ["t2", "t1"],
        "s2": ["t3", "t4"],
        "s3": ["t5"],
    }


def test_users_affected_in_window_chunks_trace_ids_and_deduplicates() -> None:
    tids = [f"t{i}" for i in range(5)]
    seen_chunks: list[list[str]] = []
    reader = MagicMock()

    def _fake_users(chunk: list[str], project_ids: list[str] | None):
        seen_chunks.append(list(chunk))
        assert project_ids == ["proj-1"]
        return {tid: {"shared", f"u-{tid}"} for tid in chunk}

    reader.distinct_end_users_by_trace_ids.side_effect = _fake_users

    with (
        patch.object(feed, "_CH_TRACE_ID_CHUNK_SIZE", 2),
        patch.object(feed, "get_reader", _reader_ctx(reader)),
    ):
        total = feed._users_affected_in_window(tids, "proj-1")

    assert len(seen_chunks) == 3
    assert all(len(c) <= 2 for c in seen_chunks)
    # 1 shared user + 5 unique per-trace users = 6.
    assert total == 6


def test_small_batches_keep_single_clickhouse_round_trip() -> None:
    proj = uuid.uuid4()
    cluster = uuid.uuid4()
    t1, t2 = uuid.uuid4(), uuid.uuid4()
    members = [(t1, None, cluster, proj), (t2, None, cluster, proj)]
    reader = MagicMock()
    reader.distinct_end_users_by_trace_ids.return_value = {str(t1): {"u1"}}
    reader.trace_session_ids_by_trace_ids.return_value = {str(t1): "s1"}

    with patch.object(feed, "get_reader", _reader_ctx(reader)):
        users = feed._fetch_users_affected_batch(members)
        sessions = feed._fetch_sessions_batch(members)

    assert users == {str(cluster): 1}
    assert sessions == {str(cluster): 1}
    assert reader.distinct_end_users_by_trace_ids.call_count == 1
    assert reader.trace_session_ids_by_trace_ids.call_count == 1
